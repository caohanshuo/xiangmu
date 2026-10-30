import os
import unittest
from unittest import mock

os.environ.setdefault("STORAGE_MODE", "json")

import app as app_module


class SecurityRegressionTests(unittest.TestCase):
    def setUp(self):
        app_module.app.config.update(TESTING=True)
        self.client = app_module.app.test_client()

    def _token(self):
        self.client.get("/login")
        with self.client.session_transaction() as session:
            return session["_csrf_token"]

    def test_post_without_csrf_is_rejected(self):
        response = self.client.post("/login", data={"phone": "x", "pass": "x"})
        self.assertEqual(response.status_code, 400)

    def test_post_with_csrf_reaches_view(self):
        response = self.client.post(
            "/login",
            data={"phone": "x", "pass": "x", "csrf_token": self._token()},
        )
        self.assertEqual(response.status_code, 200)
        self.assertIn("手机号或密码错误", response.get_data(as_text=True))

    def test_state_changes_reject_get(self):
        self.assertEqual(self.client.get("/admin/wine/0/toggle").status_code, 405)
        self.assertEqual(self.client.get("/customer/address/1/delete").status_code, 405)
        self.assertEqual(self.client.get("/sale/draft/1/confirm").status_code, 405)
        self.assertEqual(self.client.get("/admin/message/1/delete").status_code, 405)
        self.assertEqual(self.client.get("/admin/messages/clear-completed").status_code, 405)

    def test_admin_can_delete_one_message_and_clear_only_completed(self):
        token = self._token()
        with self.client.session_transaction() as session:
            session["admin"] = True
        rows = [
            {"id": 1, "status": "待回复"},
            {"id": 2, "status": "已回复"},
            {"id": 3, "status": "已回复"},
        ]
        saved = mock.Mock()
        with mock.patch.object(app_module, "load_messages", return_value=rows), \
             mock.patch.object(app_module, "save_messages", saved):
            response = self.client.post("/admin/message/2/delete", data={"csrf_token": token})
        self.assertEqual(response.status_code, 302)
        self.assertEqual([m["id"] for m in saved.call_args.args[0]], [1, 3])

        saved.reset_mock()
        with mock.patch.object(app_module, "load_messages", return_value=rows), \
             mock.patch.object(app_module, "save_messages", saved):
            response = self.client.post("/admin/messages/clear-completed", data={"csrf_token": token})
        self.assertEqual(response.status_code, 302)
        self.assertEqual([m["id"] for m in saved.call_args.args[0]], [1])

    def test_cart_uses_real_wine_index_map(self):
        body = self.client.get("/cart").get_data(as_text=True)
        self.assertIn("WINES_BY_INDEX", body)
        self.assertIn("WINES_BY_INDEX[it.index]", body)

    def test_client_purchase_flow_ui_is_rendered(self):
        cart = self.client.get("/cart").get_data(as_text=True)
        self.assertIn("checkout-steps", cart)
        self.assertIn("大家常买", cart)
        detail = self.client.get("/wine/0").get_data(as_text=True)
        self.assertIn("detail-layout", detail)
        self.assertIn("fetch('/ask', {method:'POST'", detail)

    def test_default_admin_password_fails_production_guard(self):
        with mock.patch.dict(os.environ, {"DEPLOY_GUARD": "1"}):
            with self.assertRaises(RuntimeError):
                app_module.config.assert_production_safe()

    def test_owner_dashboard_and_order_filters_render(self):
        self._token()
        with self.client.session_transaction() as session:
            session["admin"] = True
        dashboard = self.client.get("/admin")
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn("老板今日待办", dashboard.get_data(as_text=True))
        self.assertEqual(self.client.get("/admin/orders?t=receivable").status_code, 200)
        self.assertEqual(self.client.get("/admin/orders?t=unassigned").status_code, 200)

    def test_delivery_status_change_is_post_only(self):
        self.assertEqual(self.client.get("/delivery/order/1/status").status_code, 405)

    def test_ai_endpoint_is_post_only_and_throttled(self):
        self.assertEqual(self.client.get("/ask?q=test").status_code, 405)
        token = self._token()
        with mock.patch.object(app_module, "load_data", return_value=[]), \
             mock.patch.object(app_module, "ai", return_value="ok"):
            first = self.client.post("/ask", data={"q": "推荐一款", "csrf_token": token})
            second = self.client.post("/ask", data={"q": "再推荐", "csrf_token": token})
        self.assertEqual(first.status_code, 200)
        self.assertEqual(second.status_code, 429)

    def test_unmatched_customer_message_is_saved_for_dispatch(self):
        customer = {"id": 7, "name": "测试客户", "phone": "13800000000", "district": "", "addresses": []}
        token = self._token()
        with self.client.session_transaction() as session:
            session["customer_id"] = 7
        save = mock.Mock()
        with mock.patch.object(app_module, "load_customers", return_value=[customer]), \
             mock.patch.object(app_module, "load_staff", return_value=[]), \
             mock.patch.object(app_module, "load_messages", return_value=[]), \
             mock.patch.object(app_module, "save_messages", save):
            response = self.client.post("/customer/contact", data={"content": "请联系我", "csrf_token": token})
        self.assertEqual(response.status_code, 302)
        saved = save.call_args.args[0][0]
        self.assertEqual(saved["status"], "待分派")
        self.assertIsNone(saved["staff_id"])

    def test_order_assignment_rejects_disabled_or_unknown_staff(self):
        token = self._token()
        with self.client.session_transaction() as session:
            session["admin"] = True
        with mock.patch.object(app_module, "load_staff", return_value=[{"id": 1, "pw_hash": ""}]), \
             mock.patch.object(app_module.store, "assign_order") as assign:
            response = self.client.post("/admin/assign/9", data={"sid": "1", "csrf_token": token})
        self.assertEqual(response.status_code, 400)
        assign.assert_not_called()

    def test_dispatch_prefers_least_loaded_matching_active_staff(self):
        staff = [
            {"id": 1, "area": "浦东新区", "pw_hash": "active"},
            {"id": 2, "area": "浦东", "pw_hash": "active"},
            {"id": 3, "area": "浦东新区", "pw_hash": ""},
        ]
        orders = [
            {"staff_id": 1, "status": "待处理"},
            {"staff_id": 1, "status": "配送中"},
            {"staff_id": 2, "status": "已配送"},
        ]
        with mock.patch.object(app_module, "load_staff", return_value=staff), \
             mock.patch.object(app_module, "load_orders", return_value=orders):
            selected = app_module.pick_delivery_staff("浦东新区")
        self.assertEqual(selected["id"], 2)

    def test_dispatch_returns_none_when_area_has_no_active_staff(self):
        with mock.patch.object(app_module, "load_staff", return_value=[
            {"id": 1, "area": "静安区", "pw_hash": "active"},
        ]):
            self.assertIsNone(app_module.pick_delivery_staff("浦东新区"))

    def test_owner_login_uses_account_registry(self):
        token = self._token()
        owner = {"id": 8, "slug": "owner-eight", "shop_name": "八号店", "db_path": "x.db"}
        with mock.patch.object(app_module.tenants, "authenticate", return_value=owner):
            response = self.client.post("/admin/login", data={
                "role": "admin", "username": "boss8", "pass": "StrongPass!8",
                "csrf_token": token,
            })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response.headers["Location"], "/admin")
        with self.client.session_transaction() as session:
            self.assertEqual(session["admin"], 8)
            self.assertEqual(session["tenant_slug"], "owner-eight")

    def test_owner_registration_page_renders(self):
        response = self.client.get("/admin/register")
        self.assertEqual(response.status_code, 200)
        self.assertIn("创建独立店铺", response.get_data(as_text=True))


if __name__ == "__main__":
    unittest.main()
