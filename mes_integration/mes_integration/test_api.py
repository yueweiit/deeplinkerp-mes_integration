import os
from contextvars import Context
from types import SimpleNamespace
from unittest.mock import patch

import frappe
from frappe import app as frappe_app, handler
from frappe.auth import HTTPRequest
from frappe.tests import UnitTestCase
from frappe.utils import get_test_client

from mes_integration import api
from mes_integration.mes_integration.delivery_note import (
	create_draft_delivery_note_from_mes,
	retry_push_delivery_note_status_to_mes,
)
from mes_integration.mes_integration.material_request import (
	batch_issue_and_push_to_dlm,
	create_and_submit_material_request_from_mes,
	create_issue_stock_entry_from_mobile,
	get_material_request_task_status,
	issue_and_push_to_dlm_from_dialog,
)
from mes_integration.mes_integration.sales_order import (
	retry_push_sales_order_status_to_mes,
)
from mes_integration.mes_integration.stock_entry import (
	create_and_submit_stock_entry_from_mes,
	create_draft_stock_entry_from_mes,
	retry_push_stock_entry_status_to_mes,
)


class TestMESAPIHTTPMethods(UnitTestCase):
	def test_rejection_requires_frappe_login_before_dispatch(self):
		with (
			patch.dict(frappe.session, {"user": "Guest"}),
			patch.object(handler, "get_server_script_map", return_value={}),
			patch.object(api, "_mes_rejection_service") as service,
		):
			for method in ("reject_sales_order", "get_sales_order_rejection_result"):
				with self.subTest(method=method), self.assertRaises(frappe.PermissionError):
					handler.execute_cmd(f"mes_integration.api.{method}")
		service.assert_not_called()

	def test_rejection_requires_crm_app(self):
		with patch.object(
			frappe, "get_installed_apps", return_value=["frappe", "erpnext", "mes_integration"]
		), self.assertRaises(frappe.ValidationError):
			api.reject_sales_order({})

	def test_rejection_endpoints_forward_with_restricted_http_methods(self):
		with patch.object(api, "_mes_rejection_service") as service:
			api.reject_sales_order({"requestId": "REQ"})
			service.return_value.reject_from_mes.assert_called_once_with({"requestId": "REQ"})
			api.get_sales_order_rejection_result("REQ")
			service.return_value.get_rejection_result.assert_called_once_with("REQ")
		for method, allowed in ((api.reject_sales_order, ["POST"]), (api.get_sales_order_rejection_result, ["GET", "POST"])):
			self.assertIn(method, frappe.whitelisted)
			self.assertNotIn(method, frappe.guest_methods)
			self.assertEqual(frappe.allowed_http_methods_for_whitelisted_func[method], allowed)

	def test_rejection_session_posts_require_frappe_csrf_token(self):
		site_url = f"http://{frappe.local.site}"
		sites_path = os.path.abspath(frappe.local.sites_path)
		session_id = "mes-rejection-test-session"
		csrf_token = "mes-rejection-test-csrf"
		user = "mes-rejection-operator@example.invalid"
		client = get_test_client(use_cookies=False)

		def resume_session(_request):
			self.assertEqual(frappe.request.cookies.get("sid"), session_id)
			frappe.local.session = frappe._dict(user=user, sid=session_id, data=frappe._dict(csrf_token=csrf_token))
			frappe.local.login_manager = SimpleNamespace(user=user)
			frappe.conf.ignore_csrf = False

		def post(method, data, headers=None):
			return Context().run(
				client.post,
				f"/api/method/mes_integration.api.{method}",
				base_url=site_url,
				json=data,
				headers={"Cookie": f"sid={session_id}", **(headers or {})},
				buffered=True,
			)

		with (
			patch.object(HTTPRequest, "set_session", resume_session),
			patch.object(frappe_app, "_sites_path", sites_path),
			patch.object(frappe_app, "sync_database"),
			patch.object(api, "_mes_rejection_service") as service,
		):
			service.return_value.reject_from_mes.return_value = {"erpCancelled": True}
			service.return_value.get_rejection_result.return_value = {"status": "Pending"}
			for method, data in (
				("reject_sales_order", {"data": {"requestId": "REQ"}}),
				("get_sales_order_rejection_result", {"request_id": "REQ"}),
			):
				with self.subTest(method=method):
					service.reset_mock()
					rejected = post(method, data)
					self.assertEqual(rejected.status_code, 400)
					self.assertEqual(rejected.json["exc_type"], "CSRFTokenError")
					service.assert_not_called()

					accepted = post(method, data, {"X-Frappe-CSRF-Token": csrf_token})
					self.assertEqual(accepted.status_code, 200)
					service.assert_called_once()

	@patch(
		"mes_integration.mes_integration.stock_entry.create_draft_stock_entry_from_mes"
	)
	def test_create_stock_entry_submits_by_default(self, create_stock_entry):
		api.create_stock_entry(data={"stock_entry_type": "Finished Goods Receipt"})

		create_stock_entry.assert_called_once_with(
			data={"stock_entry_type": "Finished Goods Receipt"},
			stock_entry=None,
			submit=True,
		)

	@patch(
		"mes_integration.mes_integration.stock_entry.create_draft_stock_entry_from_mes"
	)
	def test_create_stock_entry_allows_explicit_draft(self, create_stock_entry):
		api.create_stock_entry(
			stock_entry={"stock_entry_type": "Semi Finished Goods Receipt"},
			submit=0,
		)

		create_stock_entry.assert_called_once_with(
			data=None,
			stock_entry={"stock_entry_type": "Semi Finished Goods Receipt"},
			submit=0,
		)

	def test_inventory_distinguishes_zero_disabled_nonstock_and_missing_items(self):
		bin_rows = [
			frappe._dict(
				item_code="ITEM-WITH-STOCK",
				warehouse="Stores - TC",
				actual_qty=5,
				reserved_qty=0,
				projected_qty=5,
				stock_uom="Nos",
			),
			frappe._dict(
				item_code="ITEM-DISABLED",
				warehouse="Stores - TC",
				actual_qty=3,
			),
		]
		item_rows = [
			frappe._dict(name="ITEM-ZERO", stock_uom="Nos", is_stock_item=1, disabled=0),
			frappe._dict(
				name="ITEM-WITH-STOCK", stock_uom="Nos", is_stock_item=1, disabled=0
			),
			frappe._dict(
				name="ITEM-DISABLED", stock_uom="Nos", is_stock_item=1, disabled=1
			),
			frappe._dict(
				name="ITEM-NONSTOCK", stock_uom="Nos", is_stock_item=0, disabled=0
			),
		]

		with (
			patch(
				"mes_integration.mes_integration.stock_entry.validate_mes_api_user"
			),
			patch.object(frappe, "has_permission", return_value=True),
			patch.object(frappe, "get_list", side_effect=[bin_rows, item_rows]),
		):
			result = api.get_batch_bin_rows(
				[
					"ITEM-ZERO",
					"ITEM-WITH-STOCK",
					"ITEM-DISABLED",
					"ITEM-NONSTOCK",
					"ITEM-MISSING",
				]
			)

		self.assertEqual(result["no_stock_item_codes"], ["ITEM-ZERO"])
		self.assertEqual(result["disabled_item_codes"], ["ITEM-DISABLED"])
		self.assertEqual(result["non_stock_item_codes"], ["ITEM-NONSTOCK"])
		self.assertEqual(result["invalid_item_codes"], ["ITEM-MISSING"])
		self.assertEqual(
			[row["item_code"] for row in result["rows"]],
			["ITEM-WITH-STOCK", "ITEM-ZERO"],
		)
		self.assertEqual(result["rows"][1]["actual_qty"], 0)

	def test_write_endpoints_only_allow_post(self):
		write_endpoints = (
			api.create_stock_entry,
			api.create_and_submit_stock_entry,
			api.create_material_request,
			api.update_sales_order_fields_batch,
			create_draft_stock_entry_from_mes,
			create_and_submit_stock_entry_from_mes,
			create_and_submit_material_request_from_mes,
			create_draft_delivery_note_from_mes,
			issue_and_push_to_dlm_from_dialog,
			create_issue_stock_entry_from_mobile,
			batch_issue_and_push_to_dlm,
			retry_push_stock_entry_status_to_mes,
			retry_push_delivery_note_status_to_mes,
			retry_push_sales_order_status_to_mes,
		)

		for endpoint in write_endpoints:
			with self.subTest(endpoint=endpoint.__name__):
				self.assertEqual(
					frappe.allowed_http_methods_for_whitelisted_func[endpoint],
					["POST"],
				)

	def test_read_endpoints_keep_get_and_post_compatibility(self):
		read_endpoints = (
			api.get_material_request_task_status,
			api.get_batch_bin_rows,
			api.get_sales_order_field_change_result,
			get_material_request_task_status,
		)

		for endpoint in read_endpoints:
			with self.subTest(endpoint=endpoint.__name__):
				self.assertEqual(
					frappe.allowed_http_methods_for_whitelisted_func[endpoint],
					["GET", "POST"],
				)
