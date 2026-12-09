#!/usr/bin/env python3
"""
樱桃云（v3.yingtaoyun.com）网页端接口的 Python 封装。

按主程序现有的 ERP 调用口径，直接封装樱桃云网页端实际使用的接口。

分三层：
  1. YingTaoClient 底层：公共参数（access-token / t_c / brand_version）、双域名、
     表单编码、限流退避、错误码。
  2. 业务方法：登录、订单、消费 / 产品行、产品目录、照片入册、备注、流程，
     每个方法注释里标出对应的主程序 ERP 接口。
  3. commit_selection_result()：入参就是主程序提交选版结果时组装的
     item_list 结构，翻译成樱桃云的一组写操作，替代原来的 onRequestCommitSelectionResult。

只依赖标准库。所有写操作都会真实改动樱桃云数据，调试请用测试订单。
"""

from __future__ import annotations

import base64
import datetime as _dt
import json
import re
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any, Iterable

from yingtao_regions import REGIONS

WEB_ORIGIN = "https://v3.yingtaoyun.com"
API_HOST = "https://api.v3.yingtaoyun.com"
API3_HOST = "https://api3.v3.yingtaoyun.com"

# 网页端走 api3 域名的接口（实测），其余走 api
API3_PATHS = {
    "/order/v1/set/info",
    "/order/v1/role/list-staffs",
    "/order/v1/report/store-tree",
    "/order/v1/order-send/list",
    "/order/v1/flw/save-file",
    "/order/v1/flw/get-all-files",
    "/order/v1/flw/del-soft-files",
    "/os/v1/user/info",
    "/member/v1/fields-display-set/senior-info",
}

BRAND_VERSION = "v3_normal"
T_C_SUFFIX = "yt765"          # t_c = reverse(base64("<毫秒时间戳>|yt765"))，实测恒定
CODE_OK = "200"
CODE_RATE_LIMITED = "100000"  # 当前请求过于频繁，请等待60秒后重试
CODE_ARREARS = "100018"       # 欠款订单无法进入选片后流程

# 流程编号（order/v1/process/list）
PROCESS_SHOOT = 20
PROCESS_RETOUCH = 30
PROCESS_SELECT = 40
PROCESS_DESIGN = 55

# 主程序的产品同步类型（item_list 的 consumption_type）
SYNC_RETAIN = 1
SYNC_ADD = 2
SYNC_DELETE = 3
SYNC_UPGRADE = 4

# 连接器新建的快件地址在地址备注里打这个标记，重复提交时找到它直接修改，不再新增
ADDRESS_SYNC_MARK = "选片同步"


class YingTaoError(RuntimeError):
    def __init__(self, path: str, code: str, message: str, data: Any = None):
        super().__init__(f"{path}: code={code} message={message}")
        self.path = path
        self.code = code
        self.message = message
        self.data = data


def make_t_c(now_ms: int | None = None) -> str:
    ms = int(time.time() * 1000) if now_ms is None else now_ms
    return base64.b64encode(f"{ms}|{T_C_SUFFIX}".encode()).decode()[::-1]


def php_form(data: dict[str, Any] | list[tuple[str, Any]]) -> list[tuple[str, str]]:
    """把嵌套 dict / list 展开成 PHP 风格的表单键：a[0][b]=..."""
    out: list[tuple[str, str]] = []

    def scalar(v: Any) -> str:
        if v is None:
            return ""
        if isinstance(v, bool):
            return "1" if v else "0"
        return str(v)

    def walk(prefix: str, v: Any) -> None:
        if isinstance(v, dict):
            for k, sub in v.items():
                walk(f"{prefix}[{k}]" if prefix else str(k), sub)
        elif isinstance(v, (list, tuple)):
            for i, sub in enumerate(v):
                walk(f"{prefix}[{i}]", sub)
        else:
            out.append((prefix, scalar(v)))

    items = data.items() if isinstance(data, dict) else data
    for k, v in items:
        walk(str(k), v)
    return out


def _photo_keys(name: str) -> list[str]:
    """照片名匹配键：原名、小写、去扩展名的小写。主程序里的照片名
    与樱桃云 flw/get-all-files 的 name 可能只差扩展名或大小写。"""
    base = (name or "").strip()
    if not base:
        return []
    lower = base.lower()
    stem = lower.rsplit(".", 1)[0] if "." in lower else lower
    return list(dict.fromkeys([base, lower, stem]))


_PROVINCE_SUFFIXES = ("壮族自治区", "回族自治区", "维吾尔自治区", "特别行政区", "自治区", "省", "市")
_CITY_SUFFIXES = ("地区", "盟", "市")


def _match_region_prefix(text: str, options: dict[str, str], suffixes: tuple[str, ...]) -> tuple[str, int] | None:
    """text 开头匹配 options（{编码: 名称}）里最长的全称或去后缀简称，返回 (编码, 匹配长度)"""
    best: tuple[str, int] | None = None
    for code, name in options.items():
        aliases = [name] + [name[:-len(s)] for s in suffixes if name.endswith(s) and len(name) - len(s) >= 2][:1]
        for a in aliases:
            if text.startswith(a) and (best is None or len(a) > best[1]):
                best = (code, len(a))
    return best


def parse_region(address: str) -> tuple[str, str, str, str] | None:
    """从一段收货地址里识别省、市、区编码，返回 (province_id, city_id, area_id, 详细地址)。
    区识别不出来时 area_id 为 "0"（樱桃云允许）；省或市识别不出来返回 None。
    省可以省略（「杭州市西湖区…」），这时按市的全称在全国唯一匹配；区只认全称，避免「西湖路」被认成西湖区。"""
    text = re.sub(r"\s+", "", address or "")
    provinces = REGIONS["86"]

    def city_first(t: str) -> tuple[str, str, int] | None:
        found = [(p, c, len(n)) for p in provinces for c, n in REGIONS.get(p, {}).items()
                 if len(n) >= 3 and t.startswith(n)]
        return found[0] if len(found) == 1 else None

    def province_first(t: str) -> tuple[str, str, int] | None:
        hit = _match_region_prefix(t, provinces, _PROVINCE_SUFFIXES)
        if hit is None:
            return None
        province, n = hit
        cities = REGIONS.get(province, {})
        city_hit = _match_region_prefix(t[n:], cities, _CITY_SUFFIXES)
        if city_hit is None and len(cities) == 1:  # 直辖市：省级下面只有一个同名市，「北京朝阳区…」可以不写市
            city_hit = (next(iter(cities)), 0)
        return (province, city_hit[0], n + city_hit[1]) if city_hit else None

    # 「吉林市…」会先被当成吉林省而认不出市，这时再按市全称认一次
    hit = province_first(text) or city_first(text)
    if hit is None:
        return None
    province, city, n = hit
    rest, area = text[n:], "0"
    district = max(((c, d) for c, d in REGIONS.get(city, {}).items() if rest.startswith(d)),
                   key=lambda x: len(x[1]), default=None)
    if district:
        area, rest = district[0], rest[len(district[1]):]
    return province, city, area, rest or text


_SSL_CONTEXT: ssl.SSLContext | None = None
# macOS 上 python.org 的 Python（及 PyInstaller 打包产物）不读系统钥匙串，默认一张根证书都没有
_MAC_KEYCHAINS = ("/System/Library/Keychains/SystemRootCertificates.keychain", "/Library/Keychains/System.keychain")


def ssl_context() -> ssl.SSLContext:
    """HTTPS 校验用的证书：默认位置没有根证书时（macOS），从系统钥匙串导出。Windows 由 Python 自动读系统证书库。"""
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        ctx = ssl.create_default_context()
        if sys.platform == "darwin" and not ctx.cert_store_stats().get("x509_ca"):
            for keychain in _MAC_KEYCHAINS:
                try:
                    pem = subprocess.run(["/usr/bin/security", "find-certificate", "-a", "-p", keychain],
                                         capture_output=True, text=True, timeout=20).stdout
                    if pem.strip():
                        ctx.load_verify_locations(cadata=pem)
                except (OSError, subprocess.SubprocessError, ssl.SSLError, ValueError):
                    continue
        _SSL_CONTEXT = ctx
    return _SSL_CONTEXT


def _jwt_exp(token: str) -> float | None:
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return float(json.loads(base64.urlsafe_b64decode(payload)).get("exp"))
    except Exception:
        return None


@dataclass
class YingTaoClient:
    token: str | None = None
    min_interval: float = 0.35          # 两次请求的最小间隔，避免触发限流
    rate_limit_wait: float = 61.0       # 被限流后的等待秒数
    rate_limit_retries: int = 1
    timeout: float = 30.0
    staff: dict[str, Any] = field(default_factory=dict)
    _last_request_at: float = 0.0

    # ------------------------------------------------------------------ 底层

    @property
    def token_expires_at(self) -> float | None:
        return _jwt_exp(self.token) if self.token else None

    def is_logged_in(self) -> bool:
        exp = self.token_expires_at
        return bool(self.token) and (exp is None or exp - time.time() > 60)

    def _url(self, path: str, query: dict[str, Any] | None, auth: bool) -> str:
        host = API3_HOST if path in API3_PATHS else API_HOST
        q: list[tuple[str, str]] = php_form(query or {})
        if auth:
            if not self.token:
                raise YingTaoError(path, "no_token", "未登录")
            q.append(("access-token", self.token))
        q += [("t_c", make_t_c()), ("brand_version", BRAND_VERSION)]
        return f"{host}{path}?{urllib.parse.urlencode(q)}"

    def _throttle(self) -> None:
        wait = self.min_interval - (time.monotonic() - self._last_request_at)
        if wait > 0:
            time.sleep(wait)
        self._last_request_at = time.monotonic()

    def request(self, method: str, path: str, *, query: dict | None = None,
                form: dict | list | None = None, auth: bool = True, raw: bool = False) -> Any:
        """发请求并返回 data；code 非 200 抛 YingTaoError，限流时自动等待重试。"""
        for attempt in range(self.rate_limit_retries + 1):
            self._throttle()
            url = self._url(path, query, auth)
            body = urllib.parse.urlencode(php_form(form)).encode() if form is not None else None
            req = urllib.request.Request(url, data=body, method=method, headers={
                "Accept": "application/json, text/plain, */*",
                "Origin": WEB_ORIGIN,
                "Referer": WEB_ORIGIN + "/",
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
                              "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
                **({"Content-Type": "application/x-www-form-urlencoded;charset=UTF-8"} if body else {}),
            })
            try:
                with urllib.request.urlopen(req, timeout=self.timeout, context=ssl_context()) as resp:
                    text = resp.read().decode("utf-8")
            except urllib.error.HTTPError as e:
                raise YingTaoError(path, f"http_{e.code}", e.reason) from e
            payload = json.loads(text)
            code = str(payload.get("code"))
            if code == CODE_RATE_LIMITED and attempt < self.rate_limit_retries:
                time.sleep(self.rate_limit_wait)
                continue
            if code != CODE_OK:
                raise YingTaoError(path, code, payload.get("message", ""), payload.get("data"))
            return payload if raw else payload.get("data")
        raise AssertionError("unreachable")

    def get(self, path: str, **query: Any) -> Any:
        return self.request("GET", path, query=query)

    def post(self, path: str, form: dict | list, **kw: Any) -> Any:
        return self.request("POST", path, form=form, **kw)

    # ------------------------------------------------------------------ 登录
    # 主程序：onCheckUserPassword / onRequestLogin / onGetShopList / onRequestLoginStatusList

    def list_brands(self, mobile: str, password: str) -> list[dict]:
        """账号下的品牌列表（登录第一步）。≈ onCheckUserPassword"""
        return self.post("/os/v1/staff/login-brand", {"mobile": mobile, "password": password}, auth=False)

    def login(self, mobile: str, password: str, brand_id: str | int | None = None) -> dict:
        """登录并保存 token（5 小时有效）。≈ onRequestLogin。密码只用于本次请求，不保存。"""
        if brand_id is None:
            brands = self.list_brands(mobile, password)
            if len(brands) != 1:
                raise YingTaoError("/os/v1/staff/login", "brand_required",
                                   f"账号下有 {len(brands)} 个品牌，需要指定 brand_id", brands)
            brand_id = brands[0]["brand_id"]
        data = self.post("/os/v1/staff/login",
                         {"mobile": mobile, "brand_id": brand_id, "password": password}, auth=False)
        self.token = data["YT_TOKEN"]
        self.staff = data.get("staffInfo") or {}
        return data

    def staff_info(self) -> dict:
        """当前员工、门店、品牌设置；注意 os_brand_password_login_close"""
        return self.get("/os/v1/staff/info")

    def list_stores(self) -> list[dict]:
        """门店列表。≈ onGetShopList"""
        return self.get("/os/v1/store/list", show_dp_staff=0, show_dp=0)

    # ------------------------------------------------------------------ 订单
    # 主程序：onGetSpUpImgOrderInfo（订单列表）、getOrderData（选片备注）

    def list_orders(self, start_date: str, end_date: str, *, keyword: str = "", page: int = 1,
                    page_size: int = 20, tab: str = "order_process_40",
                    time_type: str = "process_40_at", status: int = -1, **extra: Any) -> dict:
        """订单列表。注意 keyword 搜订单号时仍受日期范围（time_type 指定的时间）过滤。
        返回 {orders, columns, fields, totals, ...}"""
        wait_process = tab.rsplit("_", 1)[-1] if tab.startswith("order_process_") else ""
        form = {
            "tab": tab, "page": page, "page_size": page_size, "keyword": keyword, "type": 0,
            "control_status": 1, "process_status": -1, "shot_type": 0, "time_type": time_type,
            "start_time": start_date, "end_time": end_date, "order": f"{time_type} desc",
            "is_full": -1, "status": status, "user_process_notice_status": -1,
            "user_satisfaction_status": -1, "user_satisfaction_q_status": -1, "user_sel_status": -1,
            "pk_time": -1, "mshow": 0, "wait_count": 1, "wait_process": wait_process,
            "comType": tab, "with_questionnaire": 0,
        }
        form.update(extra)
        return self.post("/order/v1/order/list", form)

    def search_by_mobile(self, keyword: str) -> Any:
        """顶部精准检索：手机号或姓名"""
        return self.get("/order/v1/order/search-mobile", keyword=keyword)

    def get_order(self, oid: str | int, order_id: str) -> dict:
        """订单详情；data['list'] 是订单记录本身（note-edit 回写用）"""
        return self.get("/order/v1/order/info", id=oid, order_id=order_id)

    def get_select_note(self, order_id: str, process: int | None = None) -> dict:
        """选片备注 / 选片流程节点（POST 但只读）"""
        form: dict[str, Any] = {"order_id": order_id}
        if process is not None:
            form["process"] = process
        return self.post("/order/v1/flw/get-select-note", form)

    def get_select_remark(self, oid: str | int, order_id: str) -> str:
        """选片备注（原 mission_note / customerAsk）= 订单记录的 process_40_note"""
        rec = self.get_order(oid, order_id).get("list") or {}
        return rec.get("process_40_note") or ""

    # ------------------------------------------------------------------ 消费 / 产品行
    # 主程序：onGetOrderConsumptionContentInfo

    def list_consumptions(self, oid: str | int, order_id: str) -> list[dict]:
        """消费记录（套系 type=1 / 二销 type=2 / 零散），每条带 item[] 产品行"""
        return self.get("/order/v1/consumption/new-list", oid=oid, order_id=order_id)

    def list_consum_items(self, consum_id: str | int) -> list[dict]:
        """某条消费下的产品行（完整字段，增删改都以它为准）"""
        data = self.get("/order/v1/consum-item/list", consum_id=consum_id, page_size=100,
                        join=1, no_son_products=1)
        return data.get("list", []) if isinstance(data, dict) else data

    def list_order_products(self, oid: str | int, order_id: str) -> list[dict]:
        """订单内全部产品行（含尺寸、P 数等），对应主程序的订单产品列表"""
        return self.get("/order/v1/flw/get-products-info", order_id=order_id) or []

    def package_consum_id(self, oid: str | int, order_id: str) -> str:
        """套系消费的 consum_id（新增产品默认挂到这里）"""
        for c in self.list_consumptions(oid, order_id):
            if str(c.get("type")) == "1" and c.get("id"):
                return str(c["id"])
        raise YingTaoError("/order/v1/consumption/new-list", "no_package", "订单没有套系消费")

    def _find_item(self, consum_id: str | int, item_id: str | int) -> dict:
        for row in self.list_consum_items(consum_id):
            if str(row.get("id")) == str(item_id):
                return row
        raise YingTaoError("/order/v1/consum-item/list", "item_not_found",
                           f"消费 {consum_id} 下没有产品行 {item_id}")

    # ------------------------------------------------------------------ 产品目录
    # 主程序：onGetGoodsCategory / onGetGoodsList

    def list_product_categories(self) -> list[dict]:
        return self.get("/order/v1/product/list-category")

    def list_products(self, keyword: str | None = None, category_id: str | int | None = None,
                      page: int | None = None, page_size: int | None = None) -> list[dict]:
        """产品目录。不带参数一次返回全部（默认 pageSize=20000）"""
        q = {k: v for k, v in {"keyword": keyword, "category_id": category_id,
                               "page": page, "page_size": page_size}.items() if v is not None}
        return self.get("/order/v1/product/list", **q)

    def get_product(self, product_id: str | int) -> dict:
        return self.get("/order/v1/product/info", id=product_id)

    # ------------------------------------------------------------------ 产品行写操作

    def add_product(self, consum_id: str | int, product_id: str | int, *, number: int = 1,
                    pn: int | None = None, sn: int | None = None) -> str:
        """新增产品行，返回新行 id（consum-item.id）。会按市场价带出 product_amount。"""
        form = dict(self.get_product(product_id))
        form.update({"number": number, "consum_id": consum_id, "product_id": product_id,
                     "type": 1, "sid": 0})
        if pn is not None:
            form["pn"] = pn
        if sn is not None:
            form["sn"] = sn
        return str(self.post("/order/v1/consum-item/add", form))

    def remove_product(self, consum_id: str | int, item_id: str | int) -> None:
        """删除产品行（无确认）"""
        self.post("/order/v1/consum-item/remove", self._find_item(consum_id, item_id))

    def edit_product(self, consum_id: str | int, item_id: str | int, *, pn: int | None = None,
                     sn: int | None = None, note: str | None = None) -> None:
        """改 P 数 / 张数 / 备注。成功时 data=0，以 code 判断。"""
        row = self._find_item(consum_id, item_id)
        if pn is not None:
            row["pn"] = pn
        if sn is not None:
            row["sn"] = sn
        if note is not None:
            row["note"] = note
        self.post("/order/v1/consum-item/edit", row)

    def create_second_sale(self, order_id: str, staff_id: str | int, amount: float, *,
                           goods_id: str | int, note: str = "", process: int = PROCESS_SELECT,
                           created_at: str | None = None, ctype: int = 201,
                           cc_type: str = "升级") -> str:
        """新建二销消费（升级前必须有），返回 consum_id。
        amount 必须 > 0（0 被当成空）；created_at 不传会变成 1970-01-01，这里默认取今天。
        会计入门店 / 员工业绩，并产生未付款（欠款时选片无法完成）。"""
        form = {
            "name": "", "name_id": 0, "process": process,
            "store_group_id": ["门店", 1], "created_at": created_at or _dt.date.today().isoformat(),
            "staff_id": staff_id, "amount": f"{amount:.2f}", "price": 0,
            "share_staff_id": "", "share_amount": "", "note": note,
            "ctype": ctype, "cc_type": cc_type, "goods_id": goods_id,
            "is_store_per": 1, "is_staff_per": 1, "is_per_20": 1, "is_per_15": 1,
            "is_per_30": 1, "is_per_18": 1, "number": 1, "field": "", "grants": 0,
            "order_id": order_id, "show_goods": 0,
        }
        data = self.post("/order/v1/consumption/add", form)
        return str(data.get("data") if isinstance(data, dict) else data)

    def upgrade_product(self, order_id: str, item_id: str | int, second_consum_id: str | int,
                        new_product_id: str | int, *, old_product_name: str, note_up: str = "",
                        product_total: int = 1, pn: int = 0, sn: int = 0,
                        brand_id: str | int | None = None) -> dict:
        """原生升级：原产品行移除，新产品行挂到二销下，返回新产品行。"""
        form = {
            "id": item_id, "brand_id": brand_id or self.staff.get("brand_id", ""),
            "order_id": order_id, "consum_id": second_consum_id, "type": 1,
            "product_id": new_product_id, "back_note": "", "note_up": note_up,
            "product_total": product_total, "pn": pn, "sn": sn, "product_name": old_product_name,
        }
        rows = self.post("/order/v1/consum-item/up", form)
        return rows[0] if isinstance(rows, list) and rows else rows

    # ------------------------------------------------------------------ 照片 / 入册 / 备注

    def list_photos(self, order_id: str, photo_type: int = 2) -> list[dict]:
        """订单照片（type 1 原片 / 2 初修 / 21 …）；status 1 未处理、0 已处理、-1 淘汰"""
        return self.get("/order/v1/flw/get-all-files", order_id=order_id, type=photo_type) or []

    def list_photo_uses(self, order_id: str) -> list[dict]:
        """入册记录：id、file_id、consum_item_id、remark、photo_mark…"""
        return self.get("/order/v1/flw/get-uses-info", order_id=order_id) or []

    def _toggle_photos(self, product_item_id: str | int, file_ids: list[str]) -> bool:
        if not file_ids:
            return True
        data = self.post("/order/v1/flw/photos-to-product",
                         {"file_ids": file_ids, "product_id": product_item_id})
        return data not in ([], None)   # 返回 [] 表示没有生效

    def put_photos_in_product(self, order_id: str, product_item_id: str | int,
                              file_ids: Iterable[str | int]) -> list[str]:
        """幂等入册：photos-to-product 是切换语义，这里先查现状只提交缺的照片。
        返回最终未能入册的照片 id（例如相册类产品返回 [] 的情况）。"""
        want = [str(f) for f in file_ids]
        have = {u["file_id"] for u in self.list_photo_uses(order_id)
                if str(u.get("consum_item_id")) == str(product_item_id)}
        self._toggle_photos(product_item_id, [f for f in want if f not in have])
        now = {u["file_id"] for u in self.list_photo_uses(order_id)
               if str(u.get("consum_item_id")) == str(product_item_id)}
        return [f for f in want if f not in now]

    def remove_photos_from_product(self, order_id: str, product_item_id: str | int,
                                   file_ids: Iterable[str | int]) -> None:
        """幂等移出：只对当前确实在册的照片调用切换"""
        want = {str(f) for f in file_ids}
        have = [u["file_id"] for u in self.list_photo_uses(order_id)
                if str(u.get("consum_item_id")) == str(product_item_id) and u["file_id"] in want]
        self._toggle_photos(product_item_id, have)

    def set_photo_remark(self, use_id: str | int, remark: str) -> None:
        """单张入册照片备注（id = 入册记录 id）"""
        self.post("/order/v1/flw/edit-remark", {"id": use_id, "type": "use", "remark": remark, "editor": ""})

    def set_product_remark(self, product_item_id: str | int, remark: str) -> None:
        """产品备注（id = 产品行 id）"""
        self.post("/order/v1/flw/edit-remark",
                  {"id": product_item_id, "type": "product", "remark": remark, "editor": ""})

    def find_order_row(self, order_id: str) -> dict | None:
        """选片页签（order/list）里的那一行，没有时返回 None；还没排选片的订单（如在摄化、初修）不在里面"""
        rows = (self.list_orders("2015-01-01", (_dt.date.today() + _dt.timedelta(days=730)).isoformat(),
                                 keyword=order_id) or {}).get("orders") or []
        return next((o for o in rows if o.get("order_id") == order_id), None)

    def _order_row(self, order_id: str, api: str) -> dict:
        """订单列表里的那一行（note-edit 的底稿，也带 member_id / user_id）"""
        row = self.find_order_row(order_id)
        if row is None:
            raise YingTaoError(api, "order_not_found", f"订单列表里找不到 {order_id}")
        return row

    def update_select_note(self, oid: str | int, order_id: str, note: str) -> dict:
        """改选片备注（订单记录的 process_40_note，选片单「选片备注」一行显示的就是它）。
        走网页「备注」弹窗的保存接口 note-edit，测试单实测：
        - 底稿要用订单列表里的那一行（order/info 的 data.list 不够，服务端 500 Error #8），另加 oid，URL 带 order_id；
        - 必须带 process=40、comType=order_process_40，否则只改订单记录本身，process_40_note 不生效。"""
        row = self._order_row(order_id, "/order/v1/order/note-edit")
        form = dict(row)
        form["oid"] = row.get("id") or oid
        form["process"] = PROCESS_SELECT
        form["comType"] = f"order_process_{PROCESS_SELECT}"
        form[f"process_{PROCESS_SELECT}_note"] = note
        return self.request("POST", "/order/v1/order/note-edit", query={"order_id": order_id}, form=form)

    def list_member_addresses(self, member_id: str | int) -> list[dict]:
        """会员的快件地址；order_id 字段是关联的订单，选片单「快件信息」显示该订单关联的地址"""
        return self.get("/member/v1/member-address/info", member_id=member_id) or []

    def sync_delivery_address(self, order_id: str, address: str, name: str = "", mobile: str = "") -> dict:
        """把主程序的收货地址写成该订单的快件地址（网页「备注弹窗 → 快件地址」）。
        省市区按 parse_region 从地址文字识别；已有连接器建的地址（备注为 ADDRESS_SYNC_MARK）就改它，否则新增。
        收件人、电话为空时用订单上的。识别不出省市时抛 YingTaoError(code="address_unrecognized")；
        订单已外发后樱桃云锁定地址，edit 返回 code 100022。"""
        api = "/member/v1/member-address/add"
        region = parse_region(address)
        if region is None:
            raise YingTaoError(api, "address_unrecognized", f"认不出省市：{address}")
        province, city, area, detail = region
        row = self._order_row(order_id, api)
        member_id = row.get("member_id")
        if not member_id:
            raise YingTaoError(api, "member_not_found", f"订单 {order_id} 没有关联会员")
        fields = {"name": name or row.get("name") or "", "mobile": mobile or row.get("mobile") or "",
                  "address": detail, "areas": [province, city, area]}
        mine = next((a for a in self.list_member_addresses(member_id)
                     if a.get("order_id") == order_id and a.get("note") == ADDRESS_SYNC_MARK), None)
        if mine is None:
            return self.post(api, {**fields, "member_id": member_id, "user_id": row.get("user_id") or "",
                                   "order_id": order_id, "default": 0, "note": ADDRESS_SYNC_MARK})
        if ([str(mine.get(k)) for k in ("province_id", "city_id", "area_id")] == fields["areas"]
                and all(str(mine.get(k) or "") == fields[k] for k in ("name", "mobile", "address"))):
            return mine
        record = {k: v for k, v in mine.items() if not k.endswith("_name")}
        return self.post("/member/v1/member-address/edit", {**record, **fields})

    # ------------------------------------------------------------------ 流程

    def get_process_node(self, oid: str | int, order_id: str, process: int) -> dict:
        return self.get("/order/v1/order-process/info", id=oid, order_id=order_id, process=process, limit=0)

    def complete_process(self, oid: str | int, order_id: str, *, process: int = PROCESS_SELECT,
                         next_process: int = PROCESS_DESIGN, note: str = "",
                         clear_complete: Iterable[int] = (), clear_this_complete: bool = False) -> None:
        """完成流程（选片完成 = process 40 → 55）。订单有欠款会抛 code=100018。
        回退：在当前流程上调用，next_process 填之前的流程，clear_complete 带上目标流程。"""
        node = self.get_process_node(oid, order_id, process)
        clear = set(clear_complete)
        form = {
            "id": node["id"], "store_id": node["store_id"], "process": process,
            "process_no": node.get("process_no", 1), "oid": oid, "order_id": order_id,
            "next_store_id": node["store_id"], "next_process": next_process, "note": note,
            "control_date": "", "control_time": "", "process_staff": 0, "shoot_status": 0,
            **{f"clear_complete_{p}_at": int(p in clear) for p in (20, 40, 46, 50, 52, 55, 60)},
            "clear_this_process_complete_at": int(clear_this_complete),
            "clear_this_process_info": 0, "process_dress": 0, "current_complete_at": "",
        }
        self.post("/order/v1/order-process/complete", form)

    def complete_retouch(self, oid: str | int, order_id: str) -> bool:
        """把订单流程改成「初修完成」：完成初修（30），下个流程选片（40）。返回是否改了。
        订单当前流程已在初修之后时不改；还在初修之前（如摄化）时先把当前流程完成到初修，再完成初修。"""
        api = "/order/v1/order-process/complete"
        current = int(self._order_row(order_id, api).get("process") or 0)
        if current > PROCESS_RETOUCH:
            return False
        if current <= 0:
            raise YingTaoError(api, "process_unknown", f"订单 {order_id} 当前流程未知")
        if current < PROCESS_RETOUCH:
            self.complete_process(oid, order_id, process=current, next_process=PROCESS_RETOUCH)
        self.complete_process(oid, order_id, process=PROCESS_RETOUCH, next_process=PROCESS_SELECT)
        return True

    def rollback_process(self, oid: str | int, order_id: str, *, current_process: int,
                         back_to: int, note: str = "") -> None:
        self.complete_process(oid, order_id, process=current_process, next_process=back_to, note=note,
                              clear_complete=[back_to], clear_this_complete=True)

    def schedule_process(self, oid: str | int, order_id: str, *, process: int, date: str, time_slot: str,
                         staff_id: str | int = 0, note: str = "") -> None:
        """改流程排期（如选片日期）"""
        node = self.get_process_node(oid, order_id, process)
        form = {
            "id": node["id"], "store_id": node["store_id"], "process": process, "oid": oid,
            "order_id": order_id, "advance": 0, "control_date": date, "control_time": time_slot,
            "process_staff": staff_id, "process_staff2": "",
            **{f"process_staff{n}": 0 for n in (3, 4, 5, 6, 7, 8, 101, 10)},
            "process_rg_id": 0, "process_rg2_id": 0, "process_scenic": 0, "process_model": 1,
            "note": note, "expect_20_at": "", "process_no": node.get("process_no", 1),
            "order_num_20": "", "order_num_15": "", "wedding_date": "",
        }
        self.post("/order/v1/order-process/control", form)

    # ------------------------------------------------------------------ 提交选版结果

    def commit_selection_result(self, oid: str | int, order_id: str, item_list: list[dict], *,
                                remark: str | None = None, upgrade_mode: str = "replace",
                                second_sale: dict | None = None, photo_types: Iterable[int] = (2,),
                                complete_retouch: bool = False, complete_select: bool = False) -> dict:
        """替代 onRequestCommitSelectionResult。item_list 结构：
          _id、consumption_type(1 保留 / 2 新增 / 3 删除 / 4 升级)、consumption_id(产品行 id)、
          consumption_item_id(产品库 id，新增 / 升级时须在樱桃云产品目录里)、consumption_name、old_consumption_id、
          consumption_page_count、consumption_sheets_count、consumption_photo_data[{photo_name, photo_mark}]
        upgrade_mode：replace = 先删后增（不产生二销、不欠款，与主程序现有的升级处理一致）；
                      native = 二销 + consum-item/up，需要 second_sale={staff_id, amount}，会产生欠款。
        complete_retouch：全部产品成功后把订单流程改成「初修完成」（见 complete_retouch，已在初修之后不改）。
        返回 {"items": [...], "remark_error": str|None, "retouch_completed": bool, "process_error": str|None}，
        items 与 item_list 一一对应、顺序相同：
          {_id, consumption_type, success, consum_item_id, missing_photos, error}
        主程序用 consum_item_id 回填订单产品行 id。"""
        package_id = self.package_consum_id(oid, order_id)
        products_by_id = {str(p["id"]): p for p in self.list_order_products(oid, order_id)}
        photo_id_by_key: dict[str, str] = {}
        for t in photo_types:
            for f in self.list_photos(order_id, t):
                if str(f.get("status")) != "-1":
                    for key in _photo_keys(f["name"]):
                        photo_id_by_key.setdefault(key, str(f["id"]))

        def photo_id(name: str) -> str | None:
            for key in _photo_keys(name):
                if key in photo_id_by_key:
                    return photo_id_by_key[key]
            return None

        result: dict[str, Any] = {"items": [], "remark_error": None, "retouch_completed": False, "process_error": None}
        second_id: str | None = None
        # 主程序在樱桃云下升级时，item_list 里会同时出现
        # 「删除旧产品」和「升级（old_consumption_id=旧产品）」两条，旧产品只能删一次
        upgrade_old_ids = {str(it.get("old_consumption_id")) for it in item_list
                           if int(it.get("consumption_type", SYNC_RETAIN)) == SYNC_UPGRADE}
        removed: set[str] = set()
        # 主程序可能带来其他软件产品库的产品 id，拿去 product/info 樱桃云直接 HTTP 500，先按产品目录核对
        new_product_ids = {str(it.get("consumption_item_id") or "").strip() for it in item_list
                           if int(it.get("consumption_type", SYNC_RETAIN)) in (SYNC_ADD, SYNC_UPGRADE)} - {""}
        catalog_ids = {str(p.get("id")) for p in self.list_products() or []} if new_product_ids else set()

        def consum_of(item_id: str) -> str:
            p = products_by_id.get(str(item_id))
            return str(p["consum_id"]) if p else package_id

        for it in item_list:
            kind = int(it.get("consumption_type", SYNC_RETAIN))
            row_id = str(it.get("consumption_id") or "")
            pn, sn = it.get("consumption_page_count"), it.get("consumption_sheets_count")
            new_row = row_id
            entry: dict[str, Any] = {"_id": it.get("_id"), "consumption_type": kind, "success": False,
                                     "consum_item_id": None, "missing_photos": [], "error": ""}
            result["items"].append(entry)
            product_id = str(it.get("consumption_item_id") or "").strip()
            if kind in (SYNC_ADD, SYNC_UPGRADE) and product_id not in catalog_ids:
                # 主程序里没关联樱桃云产品，或带的不是樱桃云产品，不知道往樱桃云加哪个，整行不写
                name = str(it.get("consumption_name") or "").strip() or "未命名产品"
                reason = f"关联的产品（id {product_id}）在樱桃云产品目录里找不到" if product_id else "没有关联樱桃云产品"
                entry["error"] = f"「{name}」{reason}，未写入樱桃云，请为它选择樱桃云产品后重新提交"
                continue
            try:
                if kind == SYNC_DELETE:
                    # native 升级由 consum-item/up 移除原产品行，这里不能先删
                    if not (upgrade_mode == "native" and row_id in upgrade_old_ids):
                        self.remove_product(consum_of(row_id), row_id)
                        removed.add(row_id)
                    entry.update(success=True, consum_item_id=row_id)
                    continue
                if kind == SYNC_ADD:
                    new_row = self.add_product(package_id, it["consumption_item_id"], pn=pn, sn=sn)
                elif kind == SYNC_UPGRADE:
                    old_id = str(it["old_consumption_id"])
                    if upgrade_mode == "native":
                        if second_id is None:
                            if not second_sale:
                                raise ValueError("native 升级需要 second_sale={staff_id, amount}")
                            rec = self.get_order(oid, order_id).get("list") or {}
                            second_id = self.create_second_sale(order_id, second_sale["staff_id"],
                                                                second_sale["amount"], goods_id=rec.get("goods_id", ""),
                                                                note=second_sale.get("note", ""))
                        old = products_by_id.get(old_id, {})
                        new_row = str(self.upgrade_product(order_id, old_id, second_id, it["consumption_item_id"],
                                                           old_product_name=old.get("product_name", ""),
                                                           pn=pn or 0, sn=sn or 0).get("id"))
                    else:
                        if old_id not in removed and old_id in products_by_id:
                            self.remove_product(consum_of(old_id), old_id)
                            removed.add(old_id)
                        new_row = self.add_product(package_id, it["consumption_item_id"], pn=pn, sn=sn)
                else:  # RETAIN：P 数 / 张数有变化才改
                    cur = products_by_id.get(row_id, {})
                    if (pn is not None and str(pn) != str(cur.get("pn"))) or \
                       (sn is not None and str(sn) != str(cur.get("sn"))):
                        self.edit_product(consum_of(row_id), row_id, pn=pn, sn=sn)

                # 产品行已经落到樱桃云，后面入册失败也不能再报整行失败，否则主程序重提会重复新增
                entry.update(success=True, consum_item_id=new_row)
                photos = it.get("consumption_photo_data") or []
                ids, not_in_yingtao, marks, names = [], [], {}, {}
                for p in photos:
                    fid = photo_id(p.get("photo_name", ""))
                    if fid is None:
                        not_in_yingtao.append(p.get("photo_name", ""))
                        continue
                    ids.append(fid)
                    names.setdefault(fid, p.get("photo_name", ""))
                    if p.get("photo_mark"):
                        marks[fid] = p["photo_mark"]
                try:
                    failed = self.put_photos_in_product(order_id, new_row, ids) if ids else []
                    if marks:
                        for use in self.list_photo_uses(order_id):
                            if str(use.get("consum_item_id")) == new_row and use["file_id"] in marks:
                                self.set_photo_remark(use["id"], marks[use["file_id"]])
                except YingTaoError as e:
                    failed = ids
                    entry["error"] = f"照片入册：{e}"
                # 都用主程序里的照片名，主程序直接显示给用户
                entry["missing_photos"] = not_in_yingtao + [names.get(f, f) for f in failed]
            except (YingTaoError, KeyError, ValueError) as e:
                entry["error"] = str(e)

        if remark is not None:
            try:
                self.update_select_note(oid, order_id, remark)
            except YingTaoError as e:
                result["remark_error"] = str(e)
        all_success = all(e["success"] for e in result["items"])
        if complete_retouch and all_success:
            # 产品已经提交，改流程失败只记下来，不能让主程序整单重提
            try:
                result["retouch_completed"] = self.complete_retouch(oid, order_id)
            except (YingTaoError, KeyError, ValueError) as e:
                result["process_error"] = str(e)
        if complete_select and all_success:
            self.complete_process(oid, order_id, process=PROCESS_SELECT, next_process=PROCESS_DESIGN)
        return result


# ---------------------------------------------------------------------- 只读自检

def _demo(argv: list[str]) -> int:
    """只读自检：python3 yingtao_client.py <oid> <order_id>
    token 从环境变量 YINGTAO_TOKEN 读取（不会写入任何文件）。"""
    import os
    import sys
    token = os.environ.get("YINGTAO_TOKEN")
    if not token or len(argv) != 2:
        print(_demo.__doc__, file=sys.stderr)
        return 2
    c = YingTaoClient(token=token)
    oid, order_id = argv
    exp = c.token_expires_at
    print("token 剩余分钟:", round((exp - time.time()) / 60) if exp else "未知")
    print("员工:", (c.staff_info().get("staff") or {}).get("staff_id"))
    cats = c.list_product_categories()
    print("产品分类:", len(cats), "全量产品:", len(c.list_products()))
    prods = c.list_order_products(oid, order_id)
    print("订单产品:", [(p["id"], p["product_name"], p["pn"], p["sn"]) for p in prods])
    print("套系 consum_id:", c.package_consum_id(oid, order_id))
    print("初修照片:", [(f["id"], f["name"], f["status"]) for f in c.list_photos(order_id, 2)])
    print("入册记录:", [(u["id"], u["file_id"], u["consum_item_id"], u.get("remark")) for u in c.list_photo_uses(order_id)])
    print("选片备注:", repr(c.get_select_remark(oid, order_id)))
    return 0


if __name__ == "__main__":
    import sys
    raise SystemExit(_demo(sys.argv[1:]))
