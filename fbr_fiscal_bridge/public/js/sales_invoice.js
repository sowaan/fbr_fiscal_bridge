// Values of fbr_invoice_no that mean the invoice is not fiscalized yet.
const FBR_INVOICE_NOT_SET = ["", "Not Available"];

frappe.ui.form.on("Sales Invoice", {
	refresh(frm) {
		add_send_to_fbr_button(frm);
		show_last_fbr_error(frm);
	},
});

// While the invoice has no FBR number, show why the last attempt failed.
function show_last_fbr_error(frm) {
	const doc = frm.doc;
	if (doc.__islocal || doc.docstatus === 2 || !FBR_INVOICE_NOT_SET.includes(doc.fbr_invoice_no || "")) return;

	frappe
		.call({
			method: "fbr_fiscal_bridge.events.sales_invoice.get_last_fbr_attempt",
			args: { docname: doc.name },
		})
		.then((r) => {
			const attempt = r.message;
			if (frm.doc.name !== doc.name || !attempt || attempt.status !== "Failed") return;

			const when = frappe.datetime.str_to_user(attempt.datetime);
			const reason = frappe.utils.escape_html(attempt.error || __("No reason recorded"));
			const log_link = `<a href="/app/fbr-fiscal-component-logs/${encodeURIComponent(attempt.name)}">${__("View payload and response")}</a>`;
			frm.dashboard.set_headline(
				`${__("Last FBR attempt failed on {0}:", [when])} ${reason} &nbsp; ${log_link}`,
				"red"
			);
		});
}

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
