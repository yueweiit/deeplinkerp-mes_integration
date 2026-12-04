from unittest.mock import patch

import frappe
from frappe.tests import UnitTestCase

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
	def test_rejection_requires_mes_authentication_before_dispatch(self):
		with patch.object(api, "_validate_mes_rejection_api_user",
			side_effect=frappe.PermissionError), patch.object(frappe, "get_installed_apps") as installed:
			for call in (lambda: api.reject_sales_order({}), lambda: api.get_sales_order_rejection_result("REQ")):
				with self.assertRaises(frappe.PermissionError):
					call()
		installed.assert_not_called()

	def test_rejection_requires_crm_app(self):
		with patch.object(api, "_validate_mes_rejection_api_user"), patch.object(
			frappe, "get_installed_apps", return_value=["frappe", "erpnext", "mes_integration"]
		), self.assertRaises(frappe.ValidationError):
			api.reject_sales_order({})

	def test_rejection_binds_the_token_key_to_the_configured_user(self):
		mes_user = "mes-rejection@example.invalid"
		for label, configured, actor, header, source, owns_key, allowed in (
			("configured MES user", mes_user, mes_user, "token qa-key:qa-secret", None, True, True),
			("unconfigured", None, mes_user, "token qa-key:qa-secret", None, True, False),
			("other user", mes_user, "other@example.invalid", "token qa-key:qa-secret", None, True, False),
			("session alone", mes_user, mes_user, "", None, True, False),
			("invalid header format", mes_user, mes_user, "token  qa-key:qa-secret", None, True, False),
			("unrelated key", mes_user, mes_user, "token qa-key:qa-secret", None, False, False),
			("other source", mes_user, mes_user, "token qa-key:qa-secret", "CRM Connector", True, False),
		):
			with (
				self.subTest(case=label),
				patch.dict(frappe.conf, {"mes_api_user": configured}),
				patch.dict(frappe.session, {"user": actor}),
				patch.object(frappe, "get_request_header", side_effect={"Authorization": header, "Frappe-Authorization-Source": source}.get),
				patch.object(frappe.db, "exists", return_value=owns_key) as lookup,
			):
				if allowed:
					api._validate_mes_rejection_api_user()
					lookup.assert_called_once_with("User", {"name": mes_user, "enabled": 1, "api_key": "qa-key"})
				else:
					with self.assertRaises(frappe.PermissionError):
						api._validate_mes_rejection_api_user()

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
