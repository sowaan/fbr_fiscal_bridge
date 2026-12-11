// Values of fbr_invoice_no that mean the invoice is not fiscalized yet.
const FBR_INVOICE_NOT_SET = ["", "Not Available"];

frappe.ui.form.on("Sales Invoice", {
	refresh(frm) {
		add_send_to_fbr_button(frm);
	},
});

function add_send_to_fbr_button(frm) {
	const doc = frm.doc;
	if (doc.docstatus !== 1 || !FBR_INVOICE_NOT_SET.includes(doc.fbr_invoice_no || "")) return;
	// Credit notes made outside POS are never sent to FBR.
	if (doc.return_against && !doc.is_pos) return;
	if (!frappe.model.can_submit("Sales Invoice")) return;

	frappe.db.get_value("Company", doc.company, "is_fbr_integration").then((r) => {
		// The user may have moved to another invoice while this was loading.
		if (frm.doc.name !== doc.name || !r.message?.is_fbr_integration) return;

		frm.add_custom_button(__("Send to FBR"), () => {
			frappe.call({
				method: "fbr_fiscal_bridge.events.sales_invoice.send_to_fbr",
				args: { docname: frm.doc.name },
				freeze: true,
				freeze_message: __("Sending invoice to FBR..."),
				callback(res) {
					if (!res.message) return;
					frappe.show_alert({
						message: __("FBR Invoice No {0} received", [res.message]),
						indicator: "green",
					});
					frm.reload_doc();
				},
			});
		});
	});
}
