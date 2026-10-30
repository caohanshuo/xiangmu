import os
import json
import tempfile
import unittest
from contextlib import contextmanager
from unittest import mock

os.environ.setdefault("STORAGE_MODE", "json")

import config
import db
import store
import tenants
import app as app_module
from werkzeug.security import generate_password_hash


@contextmanager
def dispose_database_engines_after():
    try:
        yield
    finally:
        db.configure(None)


class TenantIsolationTests(unittest.TestCase):
    @staticmethod
    def _csrf(client, path):
        client.get(path)
        with client.session_transaction() as session:
            return session["_csrf_token"]

    def test_owner_auth_and_physical_database_isolation(self):
        with tempfile.TemporaryDirectory() as root, \
             mock.patch.object(config, "OWNER_DATABASE", os.path.join(root, "owners.db")), \
             mock.patch.object(config, "TENANT_DATABASE_DIR", os.path.join(root, "stores")), \
             mock.patch.object(config, "DEFAULT_STORE_DATABASE", os.path.join(root, "main.db")), \
             mock.patch.object(config, "STORAGE_MODE", "db"), \
             dispose_database_engines_after():
            tenants.ensure_registry()
            from store import db_backend
            main_url = "sqlite:///" + os.path.join(root, "main.db").replace("\\", "/")
            main_token = db.set_request_database(main_url)
            db_backend.provision_empty_store()
            db_backend.begin_request()
            try:
                # This mirrors registration during a real HTTP request, while
                # a transaction for the default store is already alive.
                alpha = tenants.register("alpha_owner", "AlphaPass!23", "甲店", "alpha-shop")
            finally:
                db_backend.end_request(commit=True)
                db.reset_request_database(main_token)
            beta = tenants.register("beta_owner", "BetaPass!234", "乙店", "beta-shop")

            self.assertEqual(tenants.authenticate("alpha_owner", "AlphaPass!23")["slug"], "alpha-shop")
            self.assertIsNone(tenants.authenticate("alpha_owner", "wrong-password"))

            token = db.set_request_database(tenants.database_url(alpha))
            try:
                store.save_data([{
                    "name": "甲店专属酒", "price": 100, "box_price": 0, "box_qty": 1,
                    "stock": 8, "cost_price": 40, "safety_stock": 2,
                    "abv": "52%vol", "aroma": "浓香型", "category": "白酒",
                    "origin": "四川", "volume": "500ml", "desc": "仅甲店可见",
                    "color": "#123456", "deleted": False,
                }])
                self.assertEqual(len(store.load_data()), 1)
            finally:
                db.reset_request_database(token)

            token = db.set_request_database(tenants.database_url(beta))
            try:
                self.assertEqual(store.load_data(), [])
            finally:
                db.reset_request_database(token)

            self.assertNotEqual(alpha["db_path"], beta["db_path"])
            self.assertTrue(os.path.exists(alpha["db_path"]))
            self.assertTrue(os.path.exists(beta["db_path"]))

    def test_web_registration_creates_two_ready_and_isolated_stores(self):
        with tempfile.TemporaryDirectory() as root, \
             mock.patch.object(config, "OWNER_DATABASE", os.path.join(root, "owners.db")), \
             mock.patch.object(config, "TENANT_DATABASE_DIR", os.path.join(root, "stores")), \
             mock.patch.object(config, "DEFAULT_STORE_DATABASE", os.path.join(root, "main.db")), \
             mock.patch.object(config, "STORAGE_MODE", "db"), \
             dispose_database_engines_after():
            tenants.ensure_registry()
            app_module.app.config.update(TESTING=True)

            def register(client, username, password, shop_name, slug):
                client.get("/admin/register")
                with client.session_transaction() as session:
                    token = session["_csrf_token"]
                response = client.post("/admin/register", data={
                    "username": username, "pass": password, "confirm": password,
                    "shop_name": shop_name, "slug": slug, "csrf_token": token,
                })
                self.assertEqual(response.status_code, 302)
                self.assertEqual(response.headers["Location"], "/admin")

            def add_wine(client, name, price):
                client.get("/admin/wine/add")
                with client.session_transaction() as session:
                    token = session["_csrf_token"]
                response = client.post("/admin/wine/add", data={
                    "name": name, "price": str(price), "stock": "12",
                    "box_price": "0", "box_qty": "1", "cost_price": "50",
                    "safety_stock": "2", "aroma": "浓香型", "abv": "52%vol",
                    "category": "白酒", "origin": "四川", "volume": "500ml",
                    "desc": "隔离测试商品", "color": "#173B5E", "csrf_token": token,
                })
                self.assertEqual(response.status_code, 302)

            alpha_client = app_module.app.test_client()
            beta_client = app_module.app.test_client()
            register(alpha_client, "alpha_owner", "AlphaPass!23", "甲店酒行", "alpha-shop")
            register(beta_client, "beta_owner", "BetaPass!234", "乙店酒行", "beta-shop")

            # A newly registered real shop starts empty; demo wines must never
            # leak into every owner's catalogue.
            alpha_empty = alpha_client.get("/s/alpha-shop").get_data(as_text=True)
            beta_empty = beta_client.get("/s/beta-shop").get_data(as_text=True)
            self.assertIn("店铺正在准备商品", alpha_empty)
            self.assertIn("店铺正在准备商品", beta_empty)
            self.assertNotIn("飞天茅台", alpha_empty)
            self.assertNotIn("飞天茅台", beta_empty)

            add_wine(alpha_client, "甲店专属酒", 199)
            add_wine(beta_client, "乙店专属酒", 299)

            alpha = tenants.get_by_slug("alpha-shop")
            beta = tenants.get_by_slug("beta-shop")
            self.assertNotEqual(alpha["db_path"], beta["db_path"])
            self.assertTrue(os.path.isfile(alpha["db_path"]))
            self.assertTrue(os.path.isfile(beta["db_path"]))

            alpha_token = db.set_request_database(tenants.database_url(alpha))
            try:
                alpha_customer = store.add_customer(
                    "alpha_customer", generate_password_hash("Customer!23"),
                    "甲店客户", "13800000001", "浦东新区")
                alpha_order = store.create_order(alpha_customer, {
                    "customer": "甲店客户", "phone": "13800000001",
                    "address": "测试路1号", "district": "浦东新区", "remark": "",
                }, [{"index": 0, "qty": 1, "mode": "瓶"}])
                store.save_messages([{
                    "id": 1, "customer_id": alpha_customer,
                    "customer_name": "甲店客户", "customer_phone": "13800000001",
                    "staff_id": None, "staff_name": "", "staff_area": "浦东新区",
                    "content": "甲店留言", "reply": "", "status": "待回复",
                    "date": "2026-09-05 12:00",
                }])
                self.assertEqual(alpha_order["order_id"], 0)
            finally:
                db.reset_request_database(alpha_token)

            beta_token = db.set_request_database(tenants.database_url(beta))
            try:
                self.assertEqual(store.load_customers(), [])
                self.assertEqual(store.load_orders(), [])
                self.assertEqual(store.load_messages(), [])
            finally:
                db.reset_request_database(beta_token)

            alpha_public = app_module.app.test_client()
            alpha_home = alpha_public.get("/s/alpha-shop", follow_redirects=True).get_data(as_text=True)
            self.assertIn("甲店酒行", alpha_home)
            self.assertIn("甲店专属酒", alpha_home)
            self.assertNotIn("乙店专属酒", alpha_home)

            beta_public = app_module.app.test_client()
            beta_home = beta_public.get("/s/beta-shop", follow_redirects=True).get_data(as_text=True)
            self.assertIn("乙店酒行", beta_home)
            self.assertIn("乙店专属酒", beta_home)
            self.assertNotIn("甲店专属酒", beta_home)

            for owner in (alpha, beta):
                token = db.set_request_database(tenants.database_url(owner))
                try:
                    self.assertEqual(len(store.load_categories()), 6)
                finally:
                    db.reset_request_database(token)

    def test_complete_owner_customer_delivery_flow(self):
        """Exercise the same multi-session path used by three real actors."""
        with tempfile.TemporaryDirectory() as root, \
             mock.patch.object(config, "OWNER_DATABASE", os.path.join(root, "owners.db")), \
             mock.patch.object(config, "TENANT_DATABASE_DIR", os.path.join(root, "stores")), \
             mock.patch.object(config, "DEFAULT_STORE_DATABASE", os.path.join(root, "main.db")), \
             mock.patch.object(config, "STORAGE_MODE", "db"), \
             dispose_database_engines_after():
            tenants.ensure_registry()
            app_module.app.config.update(TESTING=True)
            owner_client = app_module.app.test_client()

            token = self._csrf(owner_client, "/admin/register")
            response = owner_client.post("/admin/register", data={
                "username": "flow_owner", "pass": "FlowOwner!23",
                "confirm": "FlowOwner!23", "shop_name": "流程测试酒行",
                "slug": "flow-shop", "csrf_token": token,
            })
            self.assertEqual(response.headers["Location"], "/admin")

            token = self._csrf(owner_client, "/admin/wine/add")
            owner_client.post("/admin/wine/add", data={
                "name": "流程酒", "price": "128", "stock": "12",
                "box_price": "0", "box_qty": "1", "cost_price": "60",
                "safety_stock": "2", "aroma": "浓香型", "abv": "52%vol",
                "category": "白酒", "origin": "四川", "volume": "500ml",
                "desc": "全流程测试", "color": "#173B5E", "csrf_token": token,
            })
            token = self._csrf(owner_client, "/admin/staff/add")
            owner_client.post("/admin/staff/add", data={
                "name": "李师傅", "phone": "13900000001", "area": "浦东新区",
                "csrf_token": token,
            })

            customer = app_module.app.test_client()
            customer.get("/s/flow-shop")
            token = self._csrf(customer, "/register")
            response = customer.post("/register", data={
                "username": "flow_customer", "pass": "Customer!23",
                "name": "张先生", "phone": "13800000001", "district": "浦东新区",
                "csrf_token": token,
            })
            self.assertEqual(response.headers["Location"], "/customer")

            token = self._csrf(customer, "/cart")
            response = customer.post("/order/create", data={
                "items": json.dumps([{"index": 0, "qty": 1, "mode": "瓶"}]),
                "customer": "张先生", "phone": "13800000001",
                "district": "浦东新区", "address": "世纪大道1号", "remark": "电话联系",
                "csrf_token": token,
            })
            self.assertEqual(response.status_code, 200)
            self.assertIn("已为您安排", response.get_data(as_text=True))

            # The owner cannot skip the delivery worker's accept/start steps.
            token = self._csrf(owner_client, "/admin/orders")
            owner_client.post("/admin/order/0/done", data={"csrf_token": token})
            page = owner_client.get("/admin/orders").get_data(as_text=True)
            self.assertIn("待处理", page)

            delivery = app_module.app.test_client()
            token = self._csrf(delivery, "/admin/login?t=delivery")
            response = delivery.post("/admin/login?t=delivery", data={
                "pass_role": "delivery", "shop_slug": "flow-shop",
                "username": "li", "pass": "li666", "csrf_token": token,
            })
            self.assertEqual(response.headers["Location"], "/delivery/orders")
            for status in ("已接单", "配送中"):
                token = self._csrf(delivery, "/delivery/orders")
                delivery.post("/delivery/order/0/status", data={
                    "status": status, "csrf_token": token,
                })
            token = self._csrf(delivery, "/delivery/orders")
            delivery.post("/delivery/order/0/done", data={"csrf_token": token})
            token = self._csrf(delivery, "/delivery/orders?t=done")
            delivery.post("/delivery/order/0/settle", data={"csrf_token": token})

            customer_orders = customer.get("/customer/orders").get_data(as_text=True)
            self.assertIn("已送达", customer_orders)
            self.assertIn("货款已结清", customer_orders)

            owner = tenants.get_by_slug("flow-shop")
            db_token = db.set_request_database(tenants.database_url(owner))
            try:
                order = store.load_orders()[0]
                self.assertEqual(order["status"], "已配送")
                self.assertEqual(order["pay_status"], "已结清")
                self.assertEqual(order["staff_id"], 1)
                self.assertEqual(store.load_data()[0]["stock"], 11)
                self.assertEqual(store.load_sales()[0]["staff_id"], 1)
                logs = store.load_inventory_logs()
                self.assertEqual(logs[-1]["change_type"], "order_out")
                self.assertEqual(logs[-1]["qty_change"], -1)
            finally:
                db.reset_request_database(db_token)


if __name__ == "__main__":
    unittest.main()
