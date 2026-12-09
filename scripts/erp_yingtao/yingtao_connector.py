#!/usr/bin/env python3
"""
樱桃云外部 ERP 连接器：按「外部 ERP 连接器协议 v1」从 stdin 读请求、往 stdout 写结果。

协议要点：
  - 一行一个 UTF-8 JSON；请求 {"id", "method", "params"}，响应 {"id", "value"}。
  - value 与主程序 ERP 接口的返回值同构：{code, data, error, meta}，code=0 成功。
  - 方法名 = 主程序 ERP 接口名去掉 on 前缀、首字母小写（onGetGoodsList → getGoodsList）。
  - stdout 只写协议行；日志写 stderr，不输出密码、token、手机号。

登录态（token、品牌、门店、订单号→oid 缓存）保存在数据目录的 session.json；密码只在内存里
短暂保留（校验账号到选门店之间），不落盘。

用法：python3 yingtao_connector.py [--data-dir DIR]
"""

from __future__ import annotations

import argparse
import base64
import datetime as _dt
import json
import os
import re
import sys
import time
import urllib.error
from pathlib import Path
from typing import Any, Callable

from credential_store import CredentialStore, default_store
from yingtao_client import (CODE_ARREARS, CODE_RATE_LIMITED, PROCESS_SELECT, SYNC_DELETE, SYNC_RETAIN,
                            YingTaoClient, YingTaoError)

PROTOCOL_VERSION = 1
CONNECTOR_VERSION = "0.4.3"
DISPLAY_NAME = "樱桃云"
# 主程序 ERP 列表里显示的图标（与服务端下发的樱桃云 logo 相同，96×96 PNG）；打包时随 --add-data 放进程序目录
ICON_FILE = "yingtao_icon.png"
PLATFORM_YINGTAO = 3          # 主程序里樱桃云的 ERP 平台编号
ERP_NAME = "樱桃云"

CODE_OK = 0
CODE_FAIL = -1
CODE_NOT_LOGGED_IN = 5018     # 与服务端「ERP 已解绑」同码，主程序据此提示重新登录
CODE_BAD_REQUEST = -32600
CODE_UNKNOWN_METHOD = -32601
CODE_PARSE_ERROR = -32700

PENDING_PASSWORD_TTL = 600    # 校验账号后保留密码的秒数，用于随后的选门店 / 登录
RELOGIN_MARGIN = 600          # token 剩余不到这么多秒就用保存的密码提前重新登录
# 中途发现登录失效时，自动重新登录后可以重试一次的只读方法；提交选版结果不是幂等操作，不重试
RETRY_AFTER_RELOGIN = frozenset({"getShopList", "requestLoginStatusList", "getSpUpImgOrderInfo",
                                 "getOrderConsumptionContentInfo", "getGoodsCategory", "getGoodsList"})
SELECT_NOTE_MAX_BYTES = 65535  # 选片备注是 TEXT 字段，测试单实测超过即 HTTP 500
SELECT_NOTE_MARK = "——选片内容——"
SELECT_NOTE_ADDRESS = "收货地址："
SELECT_NOTE_TOTAL_RE = re.compile(r"共 \d+ 张")
CATALOG_TTL = 600             # 产品目录缓存秒数
UNCATEGORIZED_ID = "0"
UNCATEGORIZED_NAME = "未分类"

# 主程序的订单选片状态：0 不可选 / 1 可选 / 2 已选
SEL_NON_SELECTABLE, SEL_SELECTABLE, SEL_SELECTED = 0, 1, 2


def log(msg: str) -> None:
    print(f"[yingtao-connector] {msg}", file=sys.stderr, flush=True)


def ok(data: Any = None, meta: Any = None) -> dict:
    value: dict[str, Any] = {"code": CODE_OK, "data": data if data is not None else {}}
    if meta is not None:
        value["meta"] = meta
    return value


def fail(code: int, error: str, data: Any = "") -> dict:
    # 主程序个别调用方读 msg（如订单产品列表），其余读 error，两个都给
    return {"code": code, "data": data, "error": error, "msg": error}


def mask_mobile(mobile: str) -> str:
    return mobile[:3] + "****" + mobile[-4:] if len(mobile) >= 11 else "***"


def default_data_dir() -> Path:
    if os.name == "nt":
        base = os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "yingtao-connector"
    return Path.home() / ".yingtao-connector"


def _ymd(day: str) -> str:
    """主程序的 yyyyMMdd → 樱桃云的 yyyy-MM-dd；已是带横线的原样返回"""
    day = (day or "").strip()
    if len(day) == 8 and day.isdigit():
        return f"{day[:4]}-{day[4:6]}-{day[6:]}"
    return day


def _num(v: Any) -> float:
    try:
        return float(v)
    except (TypeError, ValueError):
        return 0.0


class Session:
    """本地登录态。只存 token 和展示信息；密码交给系统凭据库（credential_store）。"""

    FIELDS = ("account", "brand_id", "brand_name", "store_id", "store_name", "uid", "name", "token")

    def __init__(self, path: Path):
        self.path = path
        self.data: dict[str, Any] = {}
        self.order_oid: dict[str, str] = {}
        self.load()

    def load(self) -> None:
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        self.data = {k: raw.get(k) for k in self.FIELDS if raw.get(k) is not None}
        self.order_oid = dict(raw.get("order_oid") or {})

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps({**self.data, "order_oid": self.order_oid}, ensure_ascii=False),
                       encoding="utf-8")
        if os.name != "nt":
            os.chmod(tmp, 0o600)
        os.replace(tmp, self.path)

    def clear(self) -> None:
        self.data = {}
        self.order_oid = {}
        try:
            self.path.unlink()
        except OSError:
            pass

    @property
    def uuid(self) -> str:
        # 主程序用 uuid 匹配绑定信息，要求同一账号同一品牌稳定不变
        return f"yt-{self.data.get('brand_id', '')}-{self.data.get('uid', '')}"


class Connector:
    def __init__(self, data_dir: Path, client_factory: Callable[[], YingTaoClient] = YingTaoClient,
                 credential_store: CredentialStore | None = None):
        self.session = Session(data_dir / "session.json")
        self.credentials = credential_store if credential_store is not None else default_store(data_dir)
        self.config = self._load_config(data_dir / "config.json")
        self.client_factory = client_factory
        self.client = client_factory()
        self.client.token = self.session.data.get("token")
        self._pending: dict[str, Any] = {}      # {account, password, brands, at}
        self._catalog: tuple[float, list[dict]] | None = None
        self._stores: tuple[float, dict[str, str]] | None = None   # 门店 id → 名称，订单行补门店名用
        self.methods: dict[str, Callable[[dict], dict]] = {
            "hello": self.hello,
            "shutdown": self.shutdown,
            "checkUserPassword": self.check_user_password,
            "getShopList": self.get_shop_list,
            "requestLogin": self.request_login,
            "requestLoginStatusList": self.request_login_status_list,
            "requestLogout": self.request_logout,
            "getSpUpImgOrderInfo": self.get_order_list,
            "getOrderConsumptionContentInfo": self.get_order_products,
            "getGoodsCategory": self.get_goods_category,
            "getGoodsList": self.get_goods_list,
            "requestCommitSelectionResult": self.commit_selection_result,
        }
        self.running = True

    @staticmethod
    def _load_config(path: Path) -> dict:
        """可选配置：upgrade_mode(replace|native)、second_sale{staff_id, amount, note}、
        photo_types[]、complete_retouch(bool，默认 true)、complete_select(bool)"""
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}

    # ------------------------------------------------------------------ 分发

    def handle_line(self, line: str) -> dict | None:
        try:
            req = json.loads(line)
        except ValueError:
            return {"id": None, "value": fail(CODE_PARSE_ERROR, "请求不是合法 JSON")}
        if not isinstance(req, dict) or not isinstance(req.get("method"), str):
            return {"id": req.get("id") if isinstance(req, dict) else None,
                    "value": fail(CODE_BAD_REQUEST, "缺少 method")}
        rid, method = req.get("id"), req["method"]
        params = req.get("params") or {}
        fn = self.methods.get(method)
        if fn is None:
            return {"id": rid, "value": fail(CODE_UNKNOWN_METHOD, f"不支持的方法 {method}")}
        started = time.monotonic()
        value = self._invoke(method, fn, params)
        if value.get("code") == CODE_NOT_LOGGED_IN and method in RETRY_AFTER_RELOGIN:
            # 例如账号在别处登录导致 token 提前失效：用保存的密码重新登录后重试一次
            relogin = self._invoke(method, lambda _: ok() if self._relogin() else value, params)
            if relogin.get("code") == CODE_OK:
                value = self._invoke(method, fn, params)
        log(f"{method} code={value.get('code')} cost={time.monotonic() - started:.2f}s")
        return {"id": rid, "value": value}

    def _invoke(self, method: str, fn: Callable[[dict], dict], params: dict) -> dict:
        try:
            return fn(params)
        except YingTaoError as e:
            return self._map_error(e)
        except urllib.error.URLError as e:  # 网络不通、证书校验失败、超时等
            log(f"{method} 网络错误：{e.reason}")
            return fail(CODE_FAIL, f"连接樱桃云失败：{e.reason}")
        except Exception as e:  # 连接器自身异常不能把进程打挂
            log(f"{method} 异常：{type(e).__name__}: {e}")
            return fail(CODE_FAIL, f"连接器内部错误：{e}")

    def _map_error(self, e: YingTaoError) -> dict:
        if e.code in ("no_token", "http_401", "401") or "token" in (e.message or "").lower():
            return fail(CODE_NOT_LOGGED_IN, "樱桃云登录已失效，请重新登录")
        if e.code == CODE_RATE_LIMITED:
            return fail(int(CODE_RATE_LIMITED), "樱桃云提示请求过于频繁，请 1 分钟后再试")
        if e.code == CODE_ARREARS:
            return fail(int(CODE_ARREARS), "订单有欠款，樱桃云不允许完成选片")
        return fail(CODE_FAIL, e.message or str(e))

    def _require_login(self) -> dict | None:
        """token 快过期或已过期时用保存的密码静默重新登录；网络错误原样抛出（主程序按暂时失败处理）"""
        exp = self.client.token_expires_at
        if self.client.token and (exp is None or exp - time.time() > RELOGIN_MARGIN):
            return None
        if self._relogin() or self.client.is_logged_in():
            return None
        return fail(CODE_NOT_LOGGED_IN, "樱桃云未登录或登录已过期，请重新登录")

    def _credential_key(self) -> str | None:
        account, brand_id = self.session.data.get("account"), self.session.data.get("brand_id")
        return f"{account}:{brand_id}" if account and brand_id else None

    def _relogin(self) -> bool:
        """用保存的密码静默重新登录。樱桃云按业务码拒绝登录（如客户改了密码）时删掉保存的密码，
        之后返回 5018 让主程序提示重新登录；网络错误、限流、HTTP 层错误（网关 / WAF）原样抛出，不删密码。"""
        key = self._credential_key()
        password = self.credentials.load(key) if key else None
        if not password:
            return False
        account = self.session.data["account"]
        client = self.client_factory()
        try:
            client.login(account, password, self.session.data["brand_id"])
        except YingTaoError as e:
            if e.code == CODE_RATE_LIMITED or e.code.startswith("http_"):
                raise
            self.credentials.delete(key)
            log(f"账号 {mask_mobile(account)} 自动重新登录被拒（code={e.code}），已删除保存的密码")
            return False
        self.client = client
        self.session.data["token"] = client.token
        self.session.save()
        log(f"账号 {mask_mobile(account)} 已用保存的密码重新登录")
        return True

    # ------------------------------------------------------------------ 生命周期

    def hello(self, params: dict) -> dict:
        data = {"protocol": PROTOCOL_VERSION, "name": "yingtao-connector", "display_name": DISPLAY_NAME,
                "version": CONNECTOR_VERSION, "platforms": [PLATFORM_YINGTAO], "methods": sorted(self.methods)}
        if (icon := _icon_base64()):
            data["icon"] = icon
        return ok(data)

    def shutdown(self, params: dict) -> dict:
        self.running = False
        return ok()

    # ------------------------------------------------------------------ 登录
    # 主程序登录弹窗顺序：checkUserPassword → getShopList → requestLogin

    def _pending_password(self, account: str) -> str | None:
        p = self._pending
        if p.get("account") == account and time.time() - p.get("at", 0) < PENDING_PASSWORD_TTL:
            return p.get("password")
        return None

    def check_user_password(self, params: dict) -> dict:
        account = str(params.get("account") or "").strip()
        password = str(params.get("password") or params.get("passwd") or "")
        if not account or not password:
            return fail(CODE_FAIL, "请输入樱桃云账号和密码")
        brands = self.client.list_brands(account, password) or []
        if not brands:
            return fail(CODE_FAIL, "该账号没有可登录的樱桃云品牌")
        self._pending = {"account": account, "password": password, "brands": brands, "at": time.time()}
        log(f"账号 {mask_mobile(account)} 校验通过，品牌 {len(brands)} 个")
        return ok({"brands": [{"brand_id": str(b.get("brand_id")), "brand_name": b.get("brand_name", "")}
                              for b in brands]})

    def get_shop_list(self, params: dict) -> dict:
        """门店 id 编成「品牌id:门店id」，登录时据此选品牌。"""
        account = str(params.get("phone") or params.get("account") or "").strip()
        password = self._pending_password(account)
        shops: list[dict] = []
        if password:
            brands = self._pending.get("brands") or []
            for b in brands:
                c = self.client_factory()
                c.login(account, password, b.get("brand_id"))
                shops += self._shops_of(c, str(b.get("brand_id")), b.get("brand_name", ""), len(brands) > 1)
        elif account and account == self.session.data.get("account") and self._require_login() is None:
            # 已登录状态下刷新绑定信息时只带账号，用当前 token 取本品牌门店
            shops = self._shops_of(self.client, str(self.session.data.get("brand_id")),
                                   self.session.data.get("brand_name", ""), False)
        else:
            return fail(CODE_NOT_LOGGED_IN, "请先输入樱桃云密码")
        return ok(shops)

    @staticmethod
    def _shops_of(client: YingTaoClient, brand_id: str, brand_name: str, with_brand: bool) -> list[dict]:
        out = []
        for s in client.list_stores() or []:
            name = s.get("name", "")
            out.append({"id": f"{brand_id}:{s.get('id')}", "no": str(s.get("id")),
                        "name": f"{brand_name} / {name}" if with_brand else name})
        return out

    def request_login(self, params: dict) -> dict:
        account = str(params.get("account") or "").strip()
        password = str(params.get("passwd") or params.get("password") or "") or self._pending_password(account)
        if not account or not password:
            return fail(CODE_FAIL, "请输入樱桃云账号和密码")
        shop_id = str(params.get("shop_id") or "")
        brand_id, _, store_id = shop_id.partition(":") if ":" in shop_id else ("", "", shop_id)
        data = self.client.login(account, password, brand_id or None)
        old_key = self._credential_key()
        staff = data.get("staffInfo") or {}
        brand_name = next((b.get("brand_name", "") for b in self._pending.get("brands") or []
                           if str(b.get("brand_id")) == str(staff.get("brand_id", brand_id))), "")
        self.session.data = {
            "account": account, "brand_id": str(staff.get("brand_id", brand_id)), "brand_name": brand_name,
            "store_id": store_id or str(staff.get("store_id", "")), "uid": str(staff.get("uid", "")),
            "name": staff.get("name", ""), "token": self.client.token,
        }
        self.session.order_oid = {}
        self.session.save()
        self._pending = {}
        self._catalog = None
        self._stores = None
        key = self._credential_key()
        if old_key and old_key != key:
            self.credentials.delete(old_key)   # 换账号 / 品牌登录：旧账号的密码不再留着
        saved = self.credentials.save(key, password)
        log(f"账号 {mask_mobile(account)} 已登录樱桃云品牌 {self.session.data['brand_id']}，"
            f"{'已记住密码' if saved else '系统凭据库不可用，未记住密码'}")
        return ok({"uuid": self.session.uuid, "uid": self.session.data["uid"],
                   "name": self.session.data["name"], "account": account})

    def request_login_status_list(self, params: dict) -> dict:
        """返回本连接器负责的平台状态，主程序把它并进服务端的 erp_list（按 platform 替换）。"""
        accounts = []
        if self.session.data.get("uid") and self._logged_in_for_status():
            accounts.append({"uuid": self.session.uuid, "account": self.session.data.get("account", ""),
                             "uid": self.session.data["uid"], "name": self.session.data.get("name", "")})
        exp = self.client.token_expires_at
        return ok({"is_open_erp": True, "erp_list": [{
            "platform": PLATFORM_YINGTAO, "erp_name": ERP_NAME, "erp_config_id": 0,
            "erp_accounts": accounts, "token_expires_at": int(exp) if exp else 0,
        }]})

    def _logged_in_for_status(self) -> bool:
        """状态查询尽量不受网络影响：重新登录时网络不通，本地 token 还有效就照常带出账号，
        已过期则抛出，由主程序按暂时不可用处理（保留绑定）"""
        try:
            return self._require_login() is None
        except Exception:
            if self.client.is_logged_in():
                return True
            raise

    def request_logout(self, params: dict) -> dict:
        key = self._credential_key()
        if key:
            self.credentials.delete(key)
        self.session.clear()
        self.client = self.client_factory()
        self._pending = {}
        self._catalog = None
        self._stores = None
        return ok()

    # ------------------------------------------------------------------ 订单

    def get_order_list(self, params: dict) -> dict:
        """≈ onGetSpUpImgOrderInfo。入参沿用主程序：keywords / order_no / W_phone、start_day、end_day
        (yyyyMMdd)、page、page_size。有关键词时放宽日期：樱桃云按选片时间过滤，范围外的订单搜不到；
        选片页签里搜不到时改用顶部搜索（见 _search_orders）。"""
        if (err := self._require_login()):
            return err
        keyword = next((str(params.get(k)).strip() for k in ("order_no", "W_phone", "keywords")
                        if str(params.get(k) or "").strip()), "")
        start, end = _ymd(params.get("start_day", "")), _ymd(params.get("end_day", ""))
        if keyword or not (start and end):
            today = _dt.date.today()
            start, end = "2015-01-01", (today + _dt.timedelta(days=730)).isoformat()
        page, page_size = int(params.get("page") or 1), int(params.get("page_size") or 20)
        data = self.client.list_orders(start, end, keyword=keyword, page=page, page_size=page_size)
        orders = (data or {}).get("orders") or []
        meta_src = (data or {}).get("meta") or {}
        total = meta_src.get("total", (data or {}).get("total", len(orders)))
        if keyword and not orders:
            found = self._search_orders(keyword)
            orders, total = found[(page - 1) * page_size:page * page_size], len(found)
        rows = [self._order_row(o) for o in orders]
        self._fill_store_names(rows)
        for o in orders:
            if o.get("order_id") and o.get("id"):
                self.session.order_oid[str(o["order_id"])] = str(o["id"])
        self.session.save()
        return ok(rows, {"total": int(_num(total)), "page": page, "page_size": page_size})

    @staticmethod
    def _order_row(o: dict) -> dict:
        process = int(_num(o.get("process")))
        if o.get("complete_40_at"):
            sel = SEL_SELECTED
        elif process == PROCESS_SELECT:
            sel = SEL_SELECTABLE
        elif process > PROCESS_SELECT:
            sel = SEL_SELECTED
        else:
            sel = SEL_NON_SELECTABLE
        return {
            "order_no": o.get("order_id", ""), "oid": str(o.get("id", "")),
            "w_name": o.get("name") or o.get("baby_name") or "", "w_phone": o.get("mobile", ""),
            "bb_name": o.get("baby_name", ""), "is_xs_xuanban": sel,
            "mission_time": o.get("process_40_at") or "", "mission_note": o.get("process_40_note") or "",
            "photo_date": o.get("process_20_at") or "", "yt_process": process,
            "yt_complete_40_at": o.get("complete_40_at") or "",
            "store_id": str(o.get("store_id") or ""), "store_name": "",
        }

    def _fill_store_names(self, rows: list[dict]) -> None:
        """订单列表只有订单所属门店的 id，按门店列表补上门店名。门店列表缓存，遇到没见过的门店
        id 时最多每 CATALOG_TTL 秒重取一次；取失败时沿用旧缓存（没有就门店名留空），同样等
        CATALOG_TTL 后再重取，免得樱桃云限流时每次查订单都多等一轮。不影响订单查询。"""
        ids = {r["store_id"] for r in rows} - {""}
        if not ids:
            return
        stale = self._stores is None or (not ids <= self._stores[1].keys()
                                         and time.monotonic() - self._stores[0] >= CATALOG_TTL)
        if stale:
            names = self._stores[1] if self._stores else {}
            try:
                names = {str(s.get("id")): str(s.get("name") or "") for s in self.client.list_stores() or []}
            except (YingTaoError, OSError, ValueError) as e:
                log(f"取门店列表失败，{CATALOG_TTL // 60} 分钟内不再重取：{e}")
            self._stores = (time.monotonic(), names)
        for r in rows:
            r["store_name"] = self._stores[1].get(r["store_id"], "")

    def _search_orders(self, keyword: str) -> list[dict]:
        """网页顶部搜索（search-mobile）里的订单行。选片页签按选片时间筛，还没排选片的订单（如还在摄化、初修）
        在那里搜不到，顶部搜索不受流程限制。它返回的手机号是打码的、不带选片备注，所以只在选片页签搜不到时用；
        按手机号搜时还会混进客户（会员）行，那些没有订单号，跳过。"""
        rows = self.client.search_by_mobile(keyword)
        return [o for o in rows if isinstance(o, dict) and o.get("order_id")] if isinstance(rows, list) else []

    def _resolve_oid(self, order_no: str) -> str:
        oid = self.session.order_oid.get(order_no)
        if oid:
            return oid
        today = _dt.date.today()
        data = self.client.list_orders("2015-01-01", (today + _dt.timedelta(days=730)).isoformat(),
                                       keyword=order_no, page=1, page_size=20)
        orders = (data or {}).get("orders") or []
        match = next((o for o in orders if str(o.get("order_id")) == order_no), None)
        if match is None:
            match = next((o for o in self._search_orders(order_no) if str(o.get("order_id")) == order_no), None)
        if match:
            self.session.order_oid[order_no] = str(match["id"])
            self.session.save()
            return str(match["id"])
        raise YingTaoError("/order/v1/order/list", "order_not_found", f"樱桃云里找不到订单 {order_no}")

    # ------------------------------------------------------------------ 订单产品 / 产品目录

    def get_order_products(self, params: dict) -> dict:
        """≈ onGetOrderConsumptionContentInfo：订单内全部产品行。
        id = 产品行 id，consumption_item_id = 产品库 id。"""
        if (err := self._require_login()):
            return err
        order_no = str(params.get("order_no") or "").strip()
        if not order_no:
            return fail(CODE_FAIL, "缺少订单号")
        oid = self._resolve_oid(order_no)
        rows = []
        for p in self.client.list_order_products(oid, order_no) or []:
            w, h = self._size_cm(p)
            rows.append({
                "id": str(p.get("id")), "consumption_item_id": str(p.get("product_id")),
                "consumption_name": p.get("product_name") or p.get("name", ""),
                "consum_id": str(p.get("consum_id")), "consum_type": str(p.get("type", "")),
                "size": p.get("size") or "", "s_width": w, "s_height": h,
                "item_page_count": int(_num(p.get("pn"))), "sheets_count": int(_num(p.get("sn"))),
                "amount": int(_num(p.get("product_total")) or 1),
                "category_name": p.get("category_name") or "", "parent_goods_id": "0",
            })
        return ok(rows)

    @staticmethod
    def _size_cm(p: dict) -> tuple[float, float]:
        w, h = _num(p.get("size_w")), _num(p.get("size_h"))
        unit = (p.get("size_u") or "").strip()
        if w and h and unit in ("", "厘米", "cm", "CM"):
            return w, h
        if w and h and unit in ("英寸", "寸", "inch"):
            return round(w * 2.54, 2), round(h * 2.54, 2)
        return 0.0, 0.0

    def _products(self) -> list[dict]:
        if self._catalog and time.monotonic() - self._catalog[0] < CATALOG_TTL:
            return self._catalog[1]
        items = self.client.list_products() or []
        self._catalog = (time.monotonic(), items)
        return items

    def get_goods_category(self, params: dict) -> dict:
        if (err := self._require_login()):
            return err
        cats = [{"category_id": str(c.get("id")), "category_name": c.get("name", ""),
                 "category": c.get("name", ""), "child": []}
                for c in self.client.list_product_categories() or []]
        cats.append({"category_id": UNCATEGORIZED_ID, "category_name": UNCATEGORIZED_NAME,
                     "category": UNCATEGORIZED_NAME, "child": []})
        return ok(cats)

    def get_goods_list(self, params: dict) -> dict:
        if (err := self._require_login()):
            return err
        rows = []
        for p in self._products():
            w, h = self._size_cm(p)
            cat_name = p.get("category_name") or ""
            rows.append({
                "id": str(p.get("id")), "name": p.get("name") or p.get("product_name", ""),
                "size": p.get("size") or "", "width": w, "height": h, "unit": 1,
                "page_count": int(_num(p.get("pn"))),
                "category_id": str(p.get("category_id")) if cat_name else UNCATEGORIZED_ID,
                "category_name": cat_name or UNCATEGORIZED_NAME,
            })
        return ok(rows)

    # ------------------------------------------------------------------ 提交选版结果

    def commit_selection_result(self, params: dict) -> dict:
        """≈ onRequestCommitSelectionResult。入参与主程序提交选版结果一致：
        {order_no, current_fc, item_list[], remark}。返回 meta.commit_selection_result 与 item_list
        一一对应：{success, consumption_id, consumption_type, err_msg}，供主程序回填。"""
        if (err := self._require_login()):
            return err
        order_no = str(params.get("order_no") or "").strip()
        item_list = params.get("item_list") or []
        if not order_no:
            return fail(CODE_FAIL, "缺少订单号")
        # 选片备注、快件地址、初修完成都以选片页签里的订单行为底稿；订单不在那里（还没排选片）时整单拒绝，
        # 不能产品写进去了备注却写不进
        row = self.client.find_order_row(order_no)
        if row is None:
            return fail(CODE_FAIL, f"樱桃云的选片订单里找不到订单 {order_no}，可能还没排选片，"
                                   "请先在樱桃云把订单推进到选片再提交")
        oid = str(row["id"])
        self.session.order_oid[order_no] = oid
        self.session.save()
        cfg = self.config
        remark = params.get("remark")
        delivery = params.get("delivery")
        result = self.client.commit_selection_result(
            oid, order_no, item_list,
            remark=_compose_select_note(remark if isinstance(remark, str) else "",
                                        delivery if isinstance(delivery, dict) else None, item_list) or None,
            upgrade_mode=cfg.get("upgrade_mode", "replace"),
            second_sale=cfg.get("second_sale"),
            photo_types=tuple(cfg.get("photo_types") or (2,)),
            complete_retouch=bool(cfg.get("complete_retouch", True)),
            complete_select=bool(cfg.get("complete_select", False)))
        if result["retouch_completed"]:
            log(f"订单 {order_no} 流程已改为初修完成")
        elif result["process_error"]:
            log(f"订单 {order_no} 流程未改为初修完成：{result['process_error']}")
        address_error = ""
        address = str(delivery.get("address") or "").strip() if isinstance(delivery, dict) else ""
        if address:
            # 失败不影响产品提交，地址仍在选片备注里
            try:
                self.client.sync_delivery_address(order_no, address, str(delivery.get("name") or "").strip(),
                                                  str(delivery.get("phone") or "").strip())
            except (YingTaoError, OSError, ValueError) as e:  # 网络错误也不能让已提交的产品被当成失败
                address_error = f"收货地址未写入快件地址：{e}"
                log(address_error)
        commit = []
        for it, r in zip(item_list, result["items"]):
            commit.append({
                "success": bool(r["success"]),
                "consumption_id": r["consum_item_id"] or "",
                "consumption_type": int(it.get("consumption_type", SYNC_RETAIN)),
                "err_msg": r["error"] if not r["success"] else "",
            })
        data = {"missing_photos": {str(r["_id"]): r["missing_photos"] for r in result["items"]
                                   if r["missing_photos"]},
                "warnings": [r["error"] for r in result["items"] if r["success"] and r["error"]],
                "remark_error": result["remark_error"] or "",
                "retouch_completed": bool(result["retouch_completed"]),
                "process_error": f"订单流程未改为初修完成：{result['process_error']}" if result["process_error"] else "",
                "address_error": address_error}
        return ok(data, {"commit_selection_result": commit})


def _icon_base64() -> str:
    """hello 里带的图标；PyInstaller 打包后数据文件在 sys._MEIPASS 下"""
    try:
        return base64.b64encode((Path(getattr(sys, "_MEIPASS", Path(__file__).parent)) / ICON_FILE).read_bytes()).decode()
    except OSError:
        return ""


def _compose_select_note(remark: str, delivery: dict | None, item_list: list[dict]) -> str:
    """樱桃云选片备注（process_40_note）：手填内容 → 收货地址 → 每个产品 + 照片名。
    每次提交整段重写，重复提交不会叠加。delivery 由主程序按取件方式决定是否带：{address, name, phone}
    选片备注最多 SELECT_NOTE_MAX_BYTES 字节，超了樱桃云整条拒收，所以超长时从末尾按整行去掉产品并注明。"""
    parts = []
    remark = _strip_generated_note(remark)
    if remark.strip():
        parts.append(remark.strip())
    address = str((delivery or {}).get("address") or "").strip()
    if address:
        receiver = " ".join(str((delivery or {}).get(k) or "").strip() for k in ("name", "phone")).strip()
        parts.append(f"{SELECT_NOTE_ADDRESS}{address}" + (f"（{receiver}）" if receiver else ""))
    lines, photos = [], []
    for it in item_list:
        if int(it.get("consumption_type", SYNC_RETAIN)) == SYNC_DELETE:
            continue
        name = str(it.get("consumption_name") or "").strip() or "未命名产品"
        pn = int(_num(it.get("consumption_page_count")))
        names = [str(p.get("photo_name") or "").strip() for p in it.get("consumption_photo_data") or []]
        names = [n for n in names if n]
        photos.extend(names)
        lines.append(f"{name}" + (f"（{pn}P）" if pn > 0 else "") + "：" + ("、".join(names) or "无照片"))
    head = "\n".join(parts)
    # 有收货地址时没有产品也写标记，下次提交才认得出这行地址是连接器写的
    if not lines and not address:
        return _clip_utf8(head, SELECT_NOTE_MAX_BYTES)
    total = f"共 {len(dict.fromkeys(photos))} 张"
    kept = len(lines)
    while True:
        body = lines[:kept] + ([f"……另有 {len(lines) - kept} 个产品超出樱桃云备注长度未列出"] if kept < len(lines) else [])
        note = "\n".join(([head] if head else []) + [SELECT_NOTE_MARK, *body, total])
        if len(note.encode("utf-8")) <= SELECT_NOTE_MAX_BYTES or kept == 0:
            return _clip_utf8(note, SELECT_NOTE_MAX_BYTES)
        kept -= 1


def _strip_generated_note(remark: str) -> str:
    """去掉以前提交时连接器写进选片备注的内容：收货地址行 +「——选片内容——」到「共 N 张」（被截断的到末尾）。
    主程序把订单当前的选片备注当手填内容传回来，不去掉的话每提交一次就多一段。"""
    lines = remark.split("\n")
    while True:
        stripped = [line.strip() for line in lines]
        if SELECT_NOTE_MARK not in stripped:
            return "\n".join(lines)
        start = stripped.index(SELECT_NOTE_MARK)
        end = next((i for i in range(start + 1, len(lines)) if SELECT_NOTE_TOTAL_RE.fullmatch(stripped[i])),
                   len(lines) - 1)
        if start > 0 and stripped[start - 1].startswith(SELECT_NOTE_ADDRESS):
            start -= 1
        del lines[start:end + 1]


def _clip_utf8(text: str, max_bytes: int) -> str:
    data = text.encode("utf-8")
    return text if len(data) <= max_bytes else data[:max_bytes].decode("utf-8", errors="ignore")


def serve(connector: Connector, stdin=None, stdout=None) -> None:
    stdin = stdin or sys.stdin.buffer
    stdout = stdout or sys.stdout.buffer
    for raw in stdin:
        line = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, bytes) else raw.strip()
        if not line:
            continue
        resp = connector.handle_line(line)
        stdout.write((json.dumps(resp, ensure_ascii=False) + "\n").encode("utf-8"))
        stdout.flush()
        if not connector.running:
            break


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser(description="樱桃云外部 ERP 连接器（stdio JSON 协议 v1）")
    ap.add_argument("--data-dir", type=Path, default=default_data_dir())
    args = ap.parse_args(argv)
    serve(Connector(args.data_dir))
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
