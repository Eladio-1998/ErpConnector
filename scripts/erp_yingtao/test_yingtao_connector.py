#!/usr/bin/env python3
"""yingtao_connector 离线单测：用假客户端替代樱桃云，不发任何网络请求。

运行：python3 -m unittest scripts/erp_yingtao/test_yingtao_connector.py
"""

from __future__ import annotations

import base64
import io
import json
import sys
import tempfile
import time
import unittest
import urllib.error
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import credential_store  # noqa: E402
import yingtao_client as yc  # noqa: E402
import yingtao_connector as conn  # noqa: E402


def fake_jwt(exp: float) -> str:
    payload = base64.urlsafe_b64encode(json.dumps({"exp": exp}).encode()).decode().rstrip("=")
    return f"h.{payload}.s"


class FakeClient(yc.YingTaoClient):
    """只替换网络层：按 path 返回预置数据，并记录写操作。"""

    def __init__(self, **kw):
        super().__init__(min_interval=0, **kw)
        self.calls: list[tuple[str, str, dict]] = []
        self.items = [
            {"id": "100001", "consum_id": "200001", "product_id": "500", "product_name": "10寸测试摆台",
             "pn": "0", "sn": "0", "product_total": "1", "type": "1", "size": "25.4X25.4",
             "size_w": None, "size_h": None, "size_u": None, "category_name": "摆台"},
            {"id": "100002", "consum_id": "200001", "product_id": "501", "product_name": "12寸测试水晶册",
             "pn": "1", "sn": "0", "product_total": "1", "type": "1", "size": "",
             "size_w": "30", "size_h": "30", "size_u": "厘米", "category_name": "相册"},
        ]
        self.uses: list[dict] = []
        self.addresses: list[dict] = [{"id": "300001", "member_id": "400001", "order_id": "XX0000000001",
                                       "name": "测试", "mobile": "13800000000", "province_id": "330000",
                                       "city_id": "330100", "area_id": "0", "address": "原地址", "note": "",
                                       "province_name": "浙江省", "city_name": "杭州市", "district_name": ""}]
        self.next_row = 2000000
        self.reject_next = False   # 下一次带 token 的请求按 token 被服务端作废处理
        self.network_down = False
        self.password = "pw"
        self.login_error = ""      # 登录接口返回的错误码，如 http_403 模拟网关拦截
        self.order_process = "40"  # 测试单当前流程
        self.complete_error = ""   # 完成流程接口返回的错误码
        self.stores = [{"id": "2001", "name": "测试门店"}]
        self.stores_error = ""     # 门店列表接口返回的错误码

    def request(self, method, path, *, query=None, form=None, auth=True, raw=False):
        if self.network_down:
            raise urllib.error.URLError("network down")
        if auth and not self.token:
            raise yc.YingTaoError(path, "no_token", "未登录")
        if auth and self.reject_next:
            self.reject_next = False
            raise yc.YingTaoError(path, "http_401", "Unauthorized")
        self.calls.append((method, path, dict(form or query or {})))
        q = query or {}
        f = form or {}
        if path == "/os/v1/staff/login-brand":
            if f.get("password") != "pw":
                raise yc.YingTaoError(path, "400", "密码错误")
            return [{"brand_id": "1001", "brand_name": "测试品牌"}]
        if path == "/os/v1/staff/login":
            if self.login_error:
                raise yc.YingTaoError(path, self.login_error, "Forbidden")
            if f.get("password") != self.password:
                raise yc.YingTaoError(path, "400", "密码错误")
            return {"YT_TOKEN": fake_jwt(time.time() + 5 * 3600),
                    "staffInfo": {"uid": "u1", "name": "测试员工", "brand_id": f["brand_id"], "store_id": "2001"}}
        if path == "/os/v1/store/list":
            if self.stores_error:
                raise yc.YingTaoError(path, self.stores_error, "门店列表出错")
            return [dict(s) for s in self.stores]
        if path == "/order/v1/order/list":
            orders = [{"id": "500001", "order_id": "XX0000000001", "name": "测试", "mobile": "13800000000",
                       "store_id": "2002",
                       "process": self.order_process, "process_40_at": "2026-09-01 10:00", "process_40_note": "备注", "note": "订单备注",
                       "member_id": "400001", "user_id": "600001",
                       "complete_40_at": None},
                      {"id": "500002", "order_id": "XX0000000002", "name": "甲", "mobile": "13900000000",
                       "store_id": "2009",
                       "process": "30", "process_40_at": "2026-10-01 10:00", "complete_40_at": None}]
            kw = f.get("keyword")
            return {"orders": [o for o in orders if not kw or o["order_id"] == kw], "meta": {"total": 2}}
        if path == "/order/v1/order/search-mobile":
            # 顶部搜索：按订单号只返回订单行；按手机号混着客户（会员）行；手机号打码、不带选片备注。
            # XX0000000003 还没排选片（在初修），选片页签里搜不到
            member = {"member_id": "400003", "name": "乙", "order_num": 1}
            order = {"id": "500003", "order_id": "XX0000000003", "name": "乙", "mobile": "137****0000",
                     "baby_name": "", "store_id": "2002", "process": "30", "process_20_at": "2026-09-01 09:00",
                     "process_40_at": "", "complete_40_at": None}
            if q.get("keyword") == "XX0000000003":
                return [order]
            if q.get("keyword") == "13700000000":
                return [member, order]
            return []
        if path == "/order/v1/flw/get-products-info":
            return [dict(i) for i in self.items]
        if path == "/order/v1/consumption/new-list":
            return [{"id": "200001", "type": "1", "item": []}]
        if path == "/order/v1/consum-item/list":
            return {"list": [dict(i) for i in self.items if i["consum_id"] == str(q["consum_id"])]}
        if path == "/order/v1/product/info":
            return {"id": q["id"], "name": "新产品", "product_name": "新产品"}
        if path == "/order/v1/consum-item/add":
            self.next_row += 1
            row = {"id": str(self.next_row), "consum_id": str(f["consum_id"]), "product_id": str(f["product_id"]),
                   "product_name": "新产品", "pn": str(f.get("pn", 0)), "sn": "0", "product_total": "1"}
            self.items.append(row)
            return row["id"]
        if path == "/order/v1/consum-item/remove":
            self.items = [i for i in self.items if i["id"] != str(f["id"])]
            return 1
        if path == "/order/v1/consum-item/edit":
            for i in self.items:
                if i["id"] == str(f["id"]):
                    i["pn"] = str(f["pn"])
            return 0
        if path == "/order/v1/flw/get-all-files":
            return [{"id": "f1", "name": "IMG_0001.JPG", "status": "1"},
                    {"id": "f2", "name": "IMG_0002.jpg", "status": "-1"}]
        if path == "/order/v1/flw/get-uses-info":
            return list(self.uses)
        if path == "/order/v1/flw/photos-to-product":
            for fid in f["file_ids"]:
                self.uses.append({"id": f"use-{fid}", "file_id": fid, "consum_item_id": str(f["product_id"])})
            return "1"
        if path == "/order/v1/flw/edit-remark":
            return 1
        if path == "/order/v1/order/info":
            return {"list": {"id": "500001", "process_40_note": ""}}
        if path == "/order/v1/order/note-edit":
            return 1
        if path == "/order/v1/order-process/info":
            return {"id": f"node-{q['process']}", "store_id": "2001", "process_no": "1", "process": str(q["process"])}
        if path == "/order/v1/order-process/complete":
            if self.complete_error:
                raise yc.YingTaoError(path, self.complete_error, "流程不能完成")
            self.order_process = str(f["next_process"])
            return []
        if path == "/order/v1/product/list-category":
            return [{"id": "700001", "name": "放大"}]
        if path == "/order/v1/product/list":
            return [{"id": "800001", "name": "16寸测试放大", "size": "", "size_w": "30", "size_h": "40",
                     "size_u": "厘米", "pn": "0", "category_id": "700001", "category_name": "放大"},
                    {"id": "9", "name": "无分类", "size": "10X10", "pn": "2", "category_id": "0",
                     "category_name": ""}]
        if path == "/member/v1/member-address/info":
            return [dict(a) for a in self.addresses if a["member_id"] == str(q["member_id"])]
        if path == "/member/v1/member-address/add":
            self.next_row += 1
            rec = {k: f[k] for k in ("member_id", "order_id", "name", "mobile", "address", "note")}
            rec.update(id=str(self.next_row), province_id=f["areas"][0], city_id=f["areas"][1], area_id=f["areas"][2])
            self.addresses.append(rec)
            return rec
        if path == "/member/v1/member-address/edit":
            rec = next(a for a in self.addresses if a["id"] == f["id"])
            rec.update({k: f[k] for k in ("name", "mobile", "address")},
                       province_id=f["areas"][0], city_id=f["areas"][1], area_id=f["areas"][2])
            return rec
        raise AssertionError(f"未预置的接口 {path}")


class ConnectorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.clients: list[FakeClient] = []
        self.network_down = False
        self.password = "pw"
        self.login_error = ""
        self.store = credential_store.MemoryCredentialStore()

        def factory():
            c = FakeClient()
            c.network_down = self.network_down
            c.password = self.password
            c.login_error = self.login_error
            self.clients.append(c)
            return c

        self.factory = factory
        self.c = conn.Connector(self.dir, client_factory=factory, credential_store=self.store)

    def tearDown(self):
        self.tmp.cleanup()

    def call(self, method, params=None):
        resp = self.c.handle_line(json.dumps({"id": 7, "method": method, "params": params or {}}))
        self.assertEqual(resp["id"], 7)
        return resp["value"]

    def login(self):
        self.assertEqual(self.call("checkUserPassword", {"account": "13800138000", "password": "pw"})["code"], 0)
        shops = self.call("getShopList", {"phone": "13800138000"})
        self.assertEqual(shops["data"], [{"id": "1001:2001", "no": "2001", "name": "测试门店"}])
        v = self.call("requestLogin", {"account": "13800138000", "passwd": "pw", "shop_id": "1001:2001"})
        self.assertEqual(v["code"], 0)
        return v

    def test_protocol_errors(self):
        self.assertEqual(self.c.handle_line("{bad")["value"]["code"], conn.CODE_PARSE_ERROR)
        self.assertEqual(self.call("nope")["code"], conn.CODE_UNKNOWN_METHOD)
        hello = self.call("hello")["data"]
        self.assertEqual(hello["protocol"], 1)
        self.assertIn("requestCommitSelectionResult", hello["methods"])
        self.assertEqual(hello["display_name"], "樱桃云")
        self.assertTrue(base64.b64decode(hello["icon"]).startswith(b"\x89PNG"))

    def test_not_logged_in(self):
        self.assertEqual(self.call("getGoodsList")["code"], conn.CODE_NOT_LOGGED_IN)
        self.assertEqual(self.call("checkUserPassword", {"account": "1", "password": "x"})["code"], conn.CODE_FAIL)

    def test_login_status_and_persistence(self):
        v = self.login()
        self.assertEqual(v["data"]["uuid"], "yt-1001-u1")
        status = self.call("requestLoginStatusList")["data"]["erp_list"][0]
        self.assertEqual(status["platform"], 3)
        self.assertEqual(status["erp_accounts"][0]["uuid"], "yt-1001-u1")
        saved = json.loads((self.dir / "session.json").read_text(encoding="utf-8"))
        self.assertNotIn("password", json.dumps(saved))
        # 重启连接器后登录态还在
        again = conn.Connector(self.dir, client_factory=self.factory, credential_store=self.store)
        self.assertTrue(again.client.is_logged_in())
        # 已登录时只带账号也能取门店（刷新绑定状态的路径）
        again._pending = {}
        shops = again.handle_line(json.dumps({"id": 1, "method": "getShopList",
                                              "params": {"phone": "13800138000"}}))["value"]
        self.assertEqual(shops["data"][0]["id"], "1001:2001")
        self.assertEqual(self.call("requestLogout")["code"], 0)
        self.assertFalse((self.dir / "session.json").exists())

    def test_orders_products_catalog(self):
        self.login()
        v = self.call("getSpUpImgOrderInfo", {"keywords": "", "start_day": "20260801", "end_day": "20261231",
                                              "page": 1, "page_size": 10})
        rows = {r["order_no"]: r for r in v["data"]}
        self.assertEqual(rows["XX0000000001"]["is_xs_xuanban"], conn.SEL_SELECTABLE)
        self.assertEqual(rows["XX0000000002"]["is_xs_xuanban"], conn.SEL_NON_SELECTABLE)
        self.assertEqual(rows["XX0000000001"]["mission_note"], "备注")
        self.assertEqual(v["meta"]["total"], 2)
        form = next(f for _, path, f in reversed(self.clients[0].calls) if path == "/order/v1/order/list")
        self.assertEqual((form["start_time"], form["end_time"]), ("2026-08-01", "2026-12-31"))

        products = self.call("getOrderConsumptionContentInfo", {"order_no": "XX0000000001", "current_fc": ""})
        p = {r["id"]: r for r in products["data"]}
        self.assertEqual(p["100002"]["consumption_item_id"], "501")
        self.assertEqual((p["100002"]["s_width"], p["100002"]["s_height"]), (30.0, 30.0))
        self.assertEqual(p["100001"]["size"], "25.4X25.4")

        cats = self.call("getGoodsCategory")["data"]
        self.assertEqual([c["category_name"] for c in cats], ["放大", "未分类"])
        goods = {g["id"]: g for g in self.call("getGoodsList")["data"]}
        self.assertEqual(goods["9"]["category_name"], "未分类")
        self.assertEqual((goods["800001"]["width"], goods["800001"]["height"]), (30.0, 40.0))

    def test_order_list_store_names(self):
        """订单行带订单自己的门店，不是登录时选的门店；门店列表缓存，取不到时门店名留空。"""
        self.login()
        client = self.c.client
        client.stores = [{"id": "2001", "name": "测试门店"}, {"id": "2002", "name": "第二门店"}]

        def orders():
            v = self.call("getSpUpImgOrderInfo", {"keywords": "", "page": 1, "page_size": 10})
            self.assertEqual(v["code"], 0)
            return {r["order_no"]: (r["store_id"], r["store_name"]) for r in v["data"]}

        def store_list_calls():
            return sum(1 for _, path, _ in client.calls if path == "/os/v1/store/list")

        self.assertEqual(orders(), {"XX0000000001": ("2002", "第二门店"), "XX0000000002": ("2009", "")})
        self.assertEqual(store_list_calls(), 1)
        # 没见过的门店 id 不会每次查订单都重取门店列表
        client.stores.append({"id": "2009", "name": "新门店"})
        self.assertEqual(orders()["XX0000000002"], ("2009", ""))
        self.assertEqual(store_list_calls(), 1)
        # 缓存超过 CATALOG_TTL 后遇到没见过的门店 id 再取一次
        self.c._stores = (self.c._stores[0] - conn.CATALOG_TTL, self.c._stores[1])
        self.assertEqual(orders()["XX0000000002"], ("2009", "新门店"))
        self.assertEqual(store_list_calls(), 2)
        # 门店列表取不到：订单照常返回，没有旧缓存时门店名留空，CATALOG_TTL 内不再重取
        self.c._stores = None
        client.stores_error = "500"
        self.assertEqual(orders(), {"XX0000000001": ("2002", ""), "XX0000000002": ("2009", "")})
        self.assertEqual(store_list_calls(), 3)
        client.stores_error = ""
        self.assertEqual(orders()["XX0000000001"], ("2002", ""))
        self.assertEqual(store_list_calls(), 3)
        # 有旧缓存时取失败沿用旧门店名
        self.c._stores = (self.c._stores[0] - conn.CATALOG_TTL, {"2002": "第二门店"})
        client.stores_error = "500"
        self.assertEqual(orders(), {"XX0000000001": ("2002", "第二门店"), "XX0000000002": ("2009", "")})
        self.assertEqual(store_list_calls(), 4)
        # 重新登录后缓存清空
        client.stores_error = ""
        self.login()
        self.assertIsNone(self.c._stores)

    def test_resolve_oid_without_listing(self):
        self.login()
        v = self.call("getOrderConsumptionContentInfo", {"order_no": "XX0000000001"})
        self.assertEqual(v["code"], 0)
        self.assertEqual(self.c.session.order_oid["XX0000000001"], "500001")
        self.assertEqual(self.call("getOrderConsumptionContentInfo", {"order_no": "NOPE"})["code"], conn.CODE_FAIL)

    def test_order_search_falls_back_to_top_search(self):
        """选片页签搜不到（还没排选片）时改用顶部搜索；只取订单行，选片页签搜得到时不调顶部搜索。"""
        self.login()
        client = self.c.client
        client.stores = [{"id": "2002", "name": "第二门店"}]

        def search_calls():
            return sum(1 for _, path, _ in client.calls if path == "/order/v1/order/search-mobile")

        v = self.call("getSpUpImgOrderInfo", {"keywords": "XX0000000001", "page": 1, "page_size": 10})
        self.assertEqual([r["order_no"] for r in v["data"]], ["XX0000000001"])
        self.assertEqual(v["data"][0]["mission_note"], "备注")
        self.assertEqual(search_calls(), 0)

        v = self.call("getSpUpImgOrderInfo", {"keywords": "XX0000000003", "page": 1, "page_size": 10})
        self.assertEqual(v["code"], 0)
        self.assertEqual(v["meta"]["total"], 1)
        row = v["data"][0]
        self.assertEqual((row["order_no"], row["oid"], row["store_name"]), ("XX0000000003", "500003", "第二门店"))
        self.assertEqual((row["mission_time"], row["mission_note"]), ("", ""))
        self.assertEqual(row["is_xs_xuanban"], conn.SEL_NON_SELECTABLE)
        self.assertEqual(self.c.session.order_oid["XX0000000003"], "500003")

        # 按手机号搜：客户（会员）行没有订单号，不返回
        v = self.call("getSpUpImgOrderInfo", {"W_phone": "13700000000"})
        self.assertEqual([r["order_no"] for r in v["data"]], ["XX0000000003"])
        v = self.call("getSpUpImgOrderInfo", {"keywords": "NOPE"})
        self.assertEqual((v["code"], v["data"], v["meta"]["total"]), (0, [], 0))

        # 没查过列表、直接拉产品时，按订单号找内部 id 也走顶部搜索兜底
        self.c.session.order_oid.clear()
        self.assertEqual(self.call("getOrderConsumptionContentInfo", {"order_no": "XX0000000003"})["code"], 0)
        self.assertEqual(self.c.session.order_oid["XX0000000003"], "500003")

        # 提交不走顶部搜索：不在选片页签的订单整单拒绝，oid 已缓存也一样，什么都不写
        client.calls.clear()
        v = self.call("requestCommitSelectionResult", {"order_no": "XX0000000003", "item_list": [
            {"_id": 1, "consumption_type": yc.SYNC_ADD, "consumption_id": 0, "consumption_item_id": 800001,
             "consumption_name": "16寸测试放大", "consumption_photo_data": []}]})
        self.assertEqual(v["code"], conn.CODE_FAIL)
        self.assertIn("还没排选片", v["error"])
        self.assertEqual([p for m, p, _ in client.calls if m == "POST" and p != "/order/v1/order/list"], [])

    def test_commit_selection_result(self):
        self.login()
        item_list = [
            {"_id": 1, "consumption_type": yc.SYNC_DELETE, "consumption_id": 100001, "consumption_item_id": 500},
            {"_id": 2, "consumption_type": yc.SYNC_RETAIN, "consumption_id": 100002, "consumption_item_id": 501,
             "consumption_name": "12X12测试相册", "consumption_page_count": 12, "consumption_sheets_count": 0,
             "consumption_photo_data": [{"photo_name": "img_0001.jpg", "photo_mark": "调亮"},
                                        {"photo_name": "IMG_0002.jpg", "photo_mark": ""},
                                        {"photo_name": "IMG_9999", "photo_mark": ""}]},
            {"_id": 3, "consumption_type": yc.SYNC_ADD, "consumption_id": 0, "consumption_item_id": 800001,
             "consumption_name": "16寸测试放大", "consumption_page_count": 0, "consumption_sheets_count": 0,
             "consumption_photo_data": []},
            {"_id": 4, "consumption_type": yc.SYNC_DELETE, "consumption_id": 123, "consumption_item_id": 1},
        ]
        v = self.call("requestCommitSelectionResult",
                      {"order_no": "XX0000000001", "current_fc": "", "item_list": item_list, "remark": "选片备注",
                       "delivery": {"address": "浙江省杭州市西湖区某路1号", "name": "张三", "phone": "13800000000"}})
        self.assertEqual(v["code"], 0)
        res = v["meta"]["commit_selection_result"]
        self.assertEqual(len(res), 4)
        self.assertEqual([r["success"] for r in res], [True, True, True, False])
        self.assertEqual(res[2]["consumption_id"], "2000001")
        self.assertEqual(res[2]["consumption_type"], yc.SYNC_ADD)
        self.assertTrue(res[3]["err_msg"])
        fake = self.clients[0]
        self.assertEqual([i["id"] for i in fake.items], ["100002", "2000001"])
        self.assertEqual(fake.items[0]["pn"], "12")
        # 淘汰照片(status=-1)和樱桃云里没有的照片都算缺失；大小写不同仍能匹配
        self.assertEqual(v["data"]["missing_photos"], {"2": ["IMG_0002.jpg", "IMG_9999"]})
        self.assertEqual(fake.uses, [{"id": "use-f1", "file_id": "f1", "consum_item_id": "100002"}])
        paths = [c[1] for c in fake.calls]
        self.assertIn("/order/v1/order/note-edit", paths)
        self.assertNotIn("/order/v1/order-process/complete", paths)
        form = [c[2] for c in fake.calls if c[1] == "/order/v1/order/note-edit"][0]
        self.assertEqual((form["process"], form["comType"]), (yc.PROCESS_SELECT, "order_process_40"))
        self.assertEqual(form["note"], "订单备注")
        note = form["process_40_note"]
        self.assertEqual(note, "选片备注\n"
                               "收货地址：浙江省杭州市西湖区某路1号（张三 13800000000）\n"
                               "——选片内容——\n"
                               "12X12测试相册（12P）：img_0001.jpg、IMG_0002.jpg、IMG_9999\n"
                               "16寸测试放大：无照片\n"
                               "共 3 张")
        # 收货地址写成该订单的快件地址，原有地址不动
        self.assertEqual(v["data"]["address_error"], "")
        mine = [a for a in fake.addresses if a["note"] == yc.ADDRESS_SYNC_MARK]
        self.assertEqual(len(fake.addresses), 2)
        self.assertEqual(len(mine), 1)
        self.assertEqual((mine[0]["province_id"], mine[0]["city_id"], mine[0]["area_id"], mine[0]["address"],
                          mine[0]["name"], mine[0]["order_id"]),
                         ("330000", "330100", "330106", "某路1号", "张三", "XX0000000001"))
        # 重复提交改同一条，不新增；认不出省市时只记 address_error，提交仍成功
        for addr, expect_error in (("北京市朝阳区某街8号", False), ("地址不详", True)):
            v = self.call("requestCommitSelectionResult",
                          {"order_no": "XX0000000001", "item_list": [], "remark": "",
                           "delivery": {"address": addr, "name": "", "phone": ""}})
            self.assertEqual(v["code"], 0)
            self.assertEqual(bool(v["data"]["address_error"]), expect_error)
        mine = [a for a in fake.addresses if a["note"] == yc.ADDRESS_SYNC_MARK]
        self.assertEqual(len(mine), 1)
        self.assertEqual((mine[0]["province_id"], mine[0]["city_id"], mine[0]["area_id"], mine[0]["address"],
                          mine[0]["name"]), ("110000", "110100", "110105", "某街8号", "测试"))

    def test_parse_region(self):
        cases = {
            "浙江省杭州市西湖区某路1号": ("330000", "330100", "330106", "某路1号"),
            "杭州市西湖区某路": ("330000", "330100", "330106", "某路"),        # 省略省
            "浙江杭州西湖某店": ("330000", "330100", "0", "西湖某店"),       # 简称；区只认全称
            "北京朝阳区某街": ("110000", "110100", "110105", "某街"),        # 直辖市省掉「市」
            "吉林市船营区某路": ("220000", "220200", "220204", "某路"),          # 不能被认成吉林省
            "内蒙古呼和浩特市新城区": ("150000", "150100", "150102", "内蒙古呼和浩特市新城区"),
        }
        for text, expect in cases.items():
            self.assertEqual(yc.parse_region(text), expect, text)
        for text in ("地址地址", "杭州西湖", "西湖区某路", ""):
            self.assertIsNone(yc.parse_region(text), text)

    def test_compose_select_note_too_long(self):
        """超过樱桃云上限时从末尾按整行去掉产品并注明，总长不超过上限"""
        photos = [{"photo_name": f"照片{i:05d}.jpg"} for i in range(1500)]
        items = [{"consumption_type": yc.SYNC_ADD, "consumption_name": f"产品{n}", "consumption_photo_data": photos}
                 for n in range(3)]
        note = conn._compose_select_note("手填", None, items)
        self.assertLessEqual(len(note.encode("utf-8")), conn.SELECT_NOTE_MAX_BYTES)
        self.assertTrue(note.startswith("手填\n——选片内容——\n产品0："))
        self.assertIn("……另有 1 个产品超出樱桃云备注长度未列出\n共 1500 张", note)
        self.assertNotIn("产品2：", note)

    def test_compose_select_note_edge_cases(self):
        self.assertEqual(conn._compose_select_note("", None, []), "")
        items = [{"consumption_type": yc.SYNC_RETAIN, "consumption_name": "相框",
                  "consumption_photo_data": [{"photo_name": "a.jpg"}, {"photo_name": "a.jpg"}]},
                 {"consumption_type": yc.SYNC_DELETE, "consumption_name": "已删除"}]
        self.assertEqual(conn._compose_select_note("  ", {"address": " ", "name": "x"}, items),
                         "——选片内容——\n相框：a.jpg、a.jpg\n共 1 张")
        note = conn._compose_select_note("要求", {"address": "某地"}, [])
        self.assertEqual(note, "要求\n收货地址：某地\n——选片内容——\n共 0 张")
        # 再提交时认得出上次的地址行，不叠加
        self.assertEqual(conn._compose_select_note(note, {"address": "某地"}, []), note)
        self.assertEqual(conn._compose_select_note(note, None, []), "要求")

    def test_commit_upgrade_with_delete_of_old(self):
        """主程序樱桃云升级的真实形态：删除旧产品 + 升级新产品（old_consumption_id=旧产品）"""
        self.login()
        item_list = [
            {"_id": 1, "consumption_type": yc.SYNC_DELETE, "consumption_id": 100001, "consumption_item_id": 500},
            {"_id": 2, "consumption_type": yc.SYNC_UPGRADE, "consumption_id": 0, "consumption_item_id": 800001,
             "old_consumption_id": 100001, "consumption_page_count": 0, "consumption_sheets_count": 0},
        ]
        v = self.call("requestCommitSelectionResult", {"order_no": "XX0000000001", "item_list": item_list})
        res = v["meta"]["commit_selection_result"]
        self.assertEqual([r["success"] for r in res], [True, True], res)
        self.assertEqual(res[1]["consumption_type"], yc.SYNC_UPGRADE)
        fake = self.clients[0]
        self.assertEqual([i["id"] for i in fake.items], ["100002", res[1]["consumption_id"]])
        self.assertEqual([c[1] for c in fake.calls].count("/order/v1/consum-item/remove"), 1)

    def test_commit_completes_retouch(self):
        """全部产品提交成功后把订单流程改成初修完成；已在初修之后不改；改失败不影响提交；有产品失败不改"""
        self.login()
        fake = self.clients[0]
        add = [{"_id": 3, "consumption_type": yc.SYNC_ADD, "consumption_id": 0, "consumption_item_id": 800001,
                "consumption_name": "16寸测试放大"}]

        def commit(items):
            fake.calls.clear()
            v = self.call("requestCommitSelectionResult", {"order_no": "XX0000000001", "item_list": items})
            self.assertEqual(v["code"], 0)
            done = [(c[2]["process"], c[2]["next_process"]) for c in fake.calls
                    if c[1] == "/order/v1/order-process/complete"]
            return v["data"], done

        # 选片（40）已在初修之后：不改
        data, done = commit(add)
        self.assertEqual((data["retouch_completed"], data["process_error"], done), (False, "", []))
        # 初修（30）进行中：完成初修，下个流程选片
        fake.order_process = "30"
        data, done = commit(add)
        self.assertEqual((data["retouch_completed"], done), (True, [(30, 40)]))
        self.assertEqual(fake.order_process, "40")
        # 摄化（20）进行中：先完成到初修，再完成初修
        fake.order_process = "20"
        data, done = commit(add)
        self.assertEqual(done, [(20, 30), (30, 40)])
        self.assertEqual(fake.order_process, "40")
        # 樱桃云拒绝完成：产品照常成功，只记 process_error
        fake.order_process, fake.complete_error = "30", "100018"
        data, done = commit(add)
        self.assertEqual(data["retouch_completed"], False)
        self.assertTrue(data["process_error"].startswith("订单流程未改为初修完成："))
        # 有产品失败：不改流程
        fake.complete_error = ""
        data, done = commit([{"_id": 1, "consumption_type": yc.SYNC_ADD, "consumption_id": 0}])
        self.assertEqual((data["retouch_completed"], done), (False, []))
        self.assertEqual(fake.order_process, "30")

    def test_commit_product_without_yingtao_product(self):
        """主程序里没关联樱桃云产品的新增 / 升级：该行报中文原因且不写樱桃云，其余产品照常提交"""
        self.login()
        item_list = [
            {"_id": 1, "consumption_type": yc.SYNC_ADD, "consumption_id": 0, "consumption_name": "",
             "consumption_page_count": 3, "consumption_photo_data": [{"photo_name": "a.jpg"}]},
            {"_id": 2, "consumption_type": yc.SYNC_UPGRADE, "consumption_id": 0, "consumption_item_id": "",
             "consumption_name": "单片设计", "old_consumption_id": 100001},
            {"_id": 3, "consumption_type": yc.SYNC_ADD, "consumption_id": 0, "consumption_item_id": 800001,
             "consumption_name": "16寸测试放大"},
        ]
        v = self.call("requestCommitSelectionResult", {"order_no": "XX0000000001", "item_list": item_list})
        res = v["meta"]["commit_selection_result"]
        self.assertEqual([r["success"] for r in res], [False, False, True], res)
        self.assertEqual(res[0]["err_msg"], "「未命名产品」没有关联樱桃云产品，未写入樱桃云，请为它选择樱桃云产品后重新提交")
        self.assertIn("「单片设计」没有关联樱桃云产品", res[1]["err_msg"])
        fake = self.clients[0]
        # 升级失败时旧产品不能被删
        self.assertEqual([i["id"] for i in fake.items], ["100001", "100002", res[2]["consumption_id"]])

    def test_commit_product_not_in_catalog(self):
        """新增 / 升级带的产品 id 不在樱桃云产品目录里（如其他软件产品库的 id）：该行报中文原因，不去查 product/info"""
        self.login()
        fake = self.clients[0]
        item_list = [
            {"_id": 1, "consumption_type": yc.SYNC_ADD, "consumption_id": 0, "consumption_item_id": 2011,
             "consumption_name": "", "consumption_page_count": 3},
            {"_id": 2, "consumption_type": yc.SYNC_UPGRADE, "consumption_id": 0, "consumption_item_id": 2011,
             "consumption_name": "外部相册", "old_consumption_id": 100001},
            {"_id": 3, "consumption_type": yc.SYNC_ADD, "consumption_id": 0, "consumption_item_id": 800001,
             "consumption_name": "16寸测试放大"},
        ]
        v = self.call("requestCommitSelectionResult", {"order_no": "XX0000000001", "item_list": item_list})
        res = v["meta"]["commit_selection_result"]
        self.assertEqual([r["success"] for r in res], [False, False, True], res)
        self.assertEqual(res[0]["err_msg"], "「未命名产品」关联的产品（id 2011）在樱桃云产品目录里找不到，"
                                            "未写入樱桃云，请为它选择樱桃云产品后重新提交")
        self.assertIn("「外部相册」关联的产品（id 2011）", res[1]["err_msg"])
        self.assertEqual([str(c[2]["id"]) for c in fake.calls if c[1] == "/order/v1/product/info"], ["800001"])
        self.assertEqual([i["id"] for i in fake.items], ["100001", "100002", res[2]["consumption_id"]])
        # 没有新增 / 升级时不取产品目录
        fake.calls.clear()
        self.call("requestCommitSelectionResult",
                  {"order_no": "XX0000000001", "item_list": [{"_id": 1, "consumption_type": yc.SYNC_RETAIN,
                                                              "consumption_id": 100002}]})
        self.assertNotIn("/order/v1/product/list", [c[1] for c in fake.calls])

    def test_compose_select_note_replaces_previous(self):
        """主程序传回的备注里带着以前提交写的收货地址和选片内容：去掉后重写，不叠加；手填内容保留"""
        items = [{"consumption_type": yc.SYNC_ADD, "consumption_name": "相框", "consumption_page_count": 1,
                  "consumption_photo_data": [{"photo_name": "b.jpg"}]}]
        new_block = "——选片内容——\n相框（1P）：b.jpg\n共 1 张"
        stacked = ("备注客户要求\n——选片内容——\n方10（6P）：a.png\n共 6 张\n"
                   "——选片内容——\n未命名产品（3P）：c.jpg\n共 11 张")
        self.assertEqual(conn._compose_select_note(stacked, None, items), "备注客户要求\n" + new_block)
        # 地址行一起去掉；选片内容之后补写的手填内容保留
        previous = "要求\n收货地址：旧地址（张三）\n——选片内容——\n相框：a.jpg\n共 1 张\n后来补的"
        self.assertEqual(conn._compose_select_note(previous, {"address": "新地址"}, items),
                         "要求\n后来补的\n收货地址：新地址\n" + new_block)
        # 只有上次的内容 / 上次因超长被截断（没有「共 N 张」）
        self.assertEqual(conn._compose_select_note("——选片内容——\n相框：a.jpg\n共 1 张", None, items), new_block)
        self.assertEqual(conn._compose_select_note("手填\n——选片内容——\n相框：a.jp", None, items),
                         "手填\n" + new_block)
        # 手填内容里单独写的地址不受影响
        self.assertEqual(conn._compose_select_note("收货地址：自取", None, []), "收货地址：自取")

    def expire_token(self, seconds_left=60):
        self.c.client.token = fake_jwt(time.time() + seconds_left)

    def test_remember_password_and_auto_relogin(self):
        self.login()
        self.assertEqual(self.store.items, {"13800138000:1001": "pw"})
        self.assertNotIn("pw", (self.dir / "session.json").read_text(encoding="utf-8"))
        # token 只剩 1 分钟：调用前先用保存的密码重新登录
        self.expire_token(60)
        self.assertEqual(self.call("getGoodsList")["code"], 0)
        self.assertGreater(self.c.client.token_expires_at - time.time(), 4 * 3600)
        saved = json.loads((self.dir / "session.json").read_text(encoding="utf-8"))
        self.assertEqual(saved["token"], self.c.client.token)
        # 重启后 token 已过期：状态查询照样带出账号
        self.expire_token(-10)
        self.c.session.data["token"] = self.c.client.token
        self.c.session.save()
        again = conn.Connector(self.dir, client_factory=self.factory, credential_store=self.store)
        status = again.handle_line(json.dumps({"id": 1, "method": "requestLoginStatusList"}))["value"]
        self.assertEqual(status["data"]["erp_list"][0]["erp_accounts"][0]["uuid"], "yt-1001-u1")
        # 解绑时删掉保存的密码
        self.assertEqual(self.call("requestLogout")["code"], 0)
        self.assertEqual(self.store.items, {})

    def test_relogin_rejected_deletes_password(self):
        self.login()
        self.password = "changed"          # 客户在樱桃云改了密码
        self.expire_token(-10)
        self.assertEqual(self.call("getGoodsList")["code"], conn.CODE_NOT_LOGGED_IN)
        self.assertEqual(self.store.items, {})

    def test_network_error_keeps_password(self):
        self.login()
        self.network_down = True
        self.expire_token(-10)
        v = self.call("getGoodsList")
        self.assertEqual(v["code"], conn.CODE_FAIL)
        self.assertEqual(self.store.items, {"13800138000:1001": "pw"})

    def test_gateway_error_keeps_password(self):
        self.login()
        self.login_error = "http_403"
        self.expire_token(-10)
        self.assertEqual(self.call("getGoodsList")["code"], conn.CODE_FAIL)
        self.assertEqual(self.store.items, {"13800138000:1001": "pw"})

    def test_status_offline_with_valid_token(self):
        self.login()
        self.network_down = True
        self.expire_token(300)             # 还剩 5 分钟：想提前重登但断网
        status = self.call("requestLoginStatusList")
        self.assertEqual(status["code"], 0)
        self.assertEqual(status["data"]["erp_list"][0]["erp_accounts"][0]["uuid"], "yt-1001-u1")
        self.expire_token(-10)             # 已过期又断网：按暂时失败返回，不报「没有账号」
        self.assertEqual(self.call("requestLoginStatusList")["code"], conn.CODE_FAIL)

    def test_switch_account_removes_old_password(self):
        self.login()
        self.store.items = {"13800138000:999": "old"}
        self.c.session.data["brand_id"] = "999"   # 模拟之前登录的是另一个品牌
        self.login()
        self.assertEqual(self.store.items, {"13800138000:1001": "pw"})

    def test_broken_store_does_not_break_login(self):
        class Broken(credential_store.CredentialStore):
            def _save(self, key, password):
                raise PermissionError("locked")

            def _load(self, key):
                raise ValueError("bad")

        self.c.credentials = Broken()
        self.login()
        self.expire_token(-10)
        self.assertEqual(self.call("getGoodsList")["code"], conn.CODE_NOT_LOGGED_IN)

    def test_token_revoked_retry_read_only(self):
        self.login()
        self.c.client.reject_next = True   # token 没过期但被服务端作废（如账号在别处登录）
        self.assertEqual(self.call("getGoodsList")["code"], 0)

    def test_token_revoked_commit_not_retried(self):
        self.login()
        self.c.client.reject_next = True
        v = self.call("requestCommitSelectionResult", {"order_no": "XX0000000001", "item_list": [
            {"_id": 1, "consumption_type": yc.SYNC_ADD, "consumption_id": 0, "consumption_item_id": 800001}]})
        self.assertEqual(v["code"], conn.CODE_NOT_LOGGED_IN)
        self.assertEqual([c[1] for c in self.clients[0].calls].count("/order/v1/consum-item/add"), 0)

    def test_no_saved_password_still_requires_login(self):
        self.login()
        self.store.items.clear()
        self.expire_token(-10)
        self.assertEqual(self.call("getGoodsList")["code"], conn.CODE_NOT_LOGGED_IN)

    def test_serve_loop(self):
        lines = [json.dumps({"id": 1, "method": "hello"}), "",
                 json.dumps({"id": 2, "method": "shutdown"}), json.dumps({"id": 3, "method": "hello"})]
        out = io.BytesIO()
        conn.serve(self.c, stdin=[(l + "\n").encode() for l in lines], stdout=out)
        resp = [json.loads(l) for l in out.getvalue().decode().splitlines()]
        self.assertEqual([r["id"] for r in resp], [1, 2])


if __name__ == "__main__":
    unittest.main()
