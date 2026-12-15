#!/home/vatsky/frappe-bench/env/bin/python
#####/Users/saqibrupani/Documents/pythoncode/SkylinesVAT/frappe-bench/env/bin/python
from six import BytesIO

import frappe
from frappe import _
import json
import requests
from frappe.utils import flt, now_datetime
from pyqrcode import create as qrcreate


# FBR answers every PostData call with HTTP 200; only this Code means accepted.
# A rejection comes back as e.g. {"InvoiceNumber": "Not Available", "Code": "102",
# "Response": "Invalid data received.Invalid Total Bill Amount, ..."}.
FBR_SUCCESS_CODE = "100"


@frappe.whitelist()
def send_pos_invoice_fbr(doc, method=None, is_admin=False):
    """Post an invoice to FBR.

    Returns None for credit notes that are never sent, otherwise
    {"invoice_number", "name", "error"}: invoice_number is set only when FBR
    accepted the invoice, and error says why it was not. Every attempt is
    recorded in FBR Fiscal Component Logs; failures also go to the Error Log.
    """
    # If doc received as a JSON string
    if isinstance(doc, str):
        doc = json.loads(doc)

    name = doc.get("name")
    data = None
    try:
        # These should NEVER go to FBR
        if doc.get("return_against") and not doc.get("is_pos"):
            frappe.log_error(f"Skipped FBR API call for auto credit note: {name}",
                             "FBR Auto Credit Note Skipped")
            return

        # FBR user check
        if not is_admin and frappe.db.get_value(
            "POS Profile User",
            {"parent": doc.get("pos_profile"), "user": frappe.session.user},
            "fbr_user",
        ) != 1:
            return _fbr_failure(name, _("User {0} is not an FBR User on POS Profile {1}.").format(
                frappe.session.user, doc.get("pos_profile")))

        # Get POS settings
        pos_id, ntn_number, pos_token = frappe.db.get_value(
            'POS Profile',
            doc.get('pos_profile'),
            ['pos_id', 'ntn_no', 'pos_token']
        ) or (None, None, None)

        if not (pos_id and pos_token):
            return _fbr_failure(name, _("POS Profile {0} has no POS ID or POS Token.").format(
                doc.get("pos_profile")))

        item_list = []
        total_qty = 0
        is_return = doc.get("is_return")

        # Tax rate
        if doc.get("net_total"):
            tax_rate = round(
                (doc.get("total_taxes_and_charges") / doc.get("net_total")) * 100,
                2
            )
        else:
            tax_rate = 0

        # FBR rejects negative amounts on a credit note (Code 102: "Invalid Total
        # Bill Amount, Invalid Total Quantity, Invalid Total Sale Value, Invalid
        # Total Tax Charged"); the same return sent with positive values was
        # accepted. Returns carry negative qty and totals in ERPNext, so send
        # them positive: InvoiceType 3 is what marks the invoice as a return.
        for item in doc.get("items"):

            qty = abs(flt(item.get("qty")))
            rate = abs(flt(item.get("rate")))
            sale_value = rate * qty
            total_amount = sale_value * (1 + tax_rate / 100)
            tax_charged = (sale_value * tax_rate) / 100

            # Add item row
            item_list.append({
                "ItemCode": item.get('item_code'),
                "ItemName": item.get('item_name'),
                "Quantity": qty,
                "PCTCode": "11001010",
                "TaxRate": tax_rate,
                "SaleValue": sale_value,
                "TotalAmount": total_amount,
                "TaxCharged": tax_charged,
                "Discount": "0.0",
                "FurtherTax": 0,
                "InvoiceType": 2 if not is_return else 3,
                "RefUSIN": None
            })

            total_qty += qty

        data = {
            "InvoiceNumber": "",
            "POSID": pos_id,
            "USIN": doc.get("name"),
            "DateTime": str(doc.get('posting_date')),
            "BuyerNTN": None,
            "BuyerCNIC": None,
            "BuyerName": None,
            "BuyerPhoneNumber": None,
            "TotalBillAmount": abs(flt(doc.get('grand_total'))),
            "TotalQuantity": total_qty,
            "TotalSaleValue": abs(flt(doc.get('net_total'))),
            "TotalTaxCharged": abs(flt(doc.get('total_taxes_and_charges'))),
            "Discount": "0",
            "FurtherTax": "0",
            "PaymentMode": 1,
            "RefUSIN": None,
            "InvoiceType": 2 if not is_return else 3,
            "Items": item_list
        }

        headers = {
            "Authorization": "Bearer " + pos_token
        }

        url = "https://gw.fbr.gov.pk/imsp/v1/api/Live/PostData"

        try:
            response = requests.post(url=url, json=data, headers=headers, timeout=10)
        except requests.RequestException as e:
            return _fbr_failure(name, _("Could not reach FBR: {0}").format(e), data)

        try:
            res_data = response.json()
        except ValueError:
            res_data = None

        response_log = {
            "http_status": response.status_code,
            "body": res_data if res_data is not None else response.text[:2000],
        }

        if not isinstance(res_data, dict):
            return _fbr_failure(
                name,
                _("FBR returned HTTP {0} with an unreadable response: {1}").format(
                    response.status_code, (response.text or "")[:300]),
                data,
                response_log,
            )

        invoice_number = res_data.get("InvoiceNumber")
        code = str(res_data.get("Code") or "")

        # A rejection still carries an InvoiceNumber ("Not Available"), so the
        # Code decides, not whether an invoice number came back.
        if code != FBR_SUCCESS_CODE or invoice_number in FBR_INVOICE_NOT_SET:
            # Mark it as tried, as before, so the repost job and the Send to FBR
            # button pick it up, but don't make a QR code: generate_fbr_barcode
            # never replaces an existing file, so a later success would keep it.
            frappe.db.set_value("Sales Invoice", name, "fbr_invoice_no", "Not Available",
                                update_modified=False)
            return _fbr_failure(
                name,
                _("FBR rejected {0} (Code {1}): {2}").format(
                    name, code or "-", res_data.get("Response") or _("no reason given")),
                data,
                response_log,
            )

        _log_fbr_attempt(name, "Success", data, response_log, invoice_number)
        # Save the invoice number (commits, which also keeps the log above)
        set_invoice_number('Sales Invoice', name, invoice_number)
        return {"invoice_number": invoice_number, "name": name, "error": None}

    except Exception as e:
        return _fbr_failure(name, _("Error while sending {0} to FBR: {1}").format(name, e), data,
                            traceback=frappe.get_traceback())


def _fbr_failure(name, message, payload=None, response=None, traceback=None):
    """Record why an invoice did not get an FBR number and return it to the caller.

    Commits, as the old code did on every FBR response, so the record survives
    a later rollback (send_to_fbr throws right after a failure).
    """
    try:
        details = [message, "", "Payload: " + json.dumps(payload, default=str),
                   "Response: " + json.dumps(response, default=str)]
        if traceback:
            details += ["", traceback]
        frappe.log_error("\n".join(details), f"FBR Error: {name}")

        response_log = dict(response or {})
        response_log["error"] = message
        _log_fbr_attempt(name, "Failed", payload, response_log)
        frappe.db.commit()
    except Exception:
        # Recording the failure must never break invoice submission.
        frappe.log_error(frappe.get_traceback(), "FBR Error Logging Failed")

    return {"invoice_number": None, "name": name, "error": message}


def _log_fbr_attempt(name, status, payload=None, response=None, fiscal_invoice_number=None):
    """One FBR Fiscal Component Logs row per attempt: what was sent and what FBR said."""
    try:
        frappe.get_doc({
            "doctype": "FBR Fiscal Component Logs",
            "sales_invoice": name,
            "status": status,
            "fiscal_invoice_number": fiscal_invoice_number,
            "datetime": now_datetime(),
            "payload": json.dumps(payload, indent=1, default=str) if payload is not None else None,
            "response": json.dumps(response, indent=1, default=str) if response is not None else None,
        }).insert(ignore_permissions=True)
    except Exception:
        frappe.log_error(frappe.get_traceback(), "FBR Fiscal Component Log Failed")


@frappe.whitelist()
def get_last_fbr_attempt(docname):
    """The latest FBR attempt for a Sales Invoice, for the form's status headline."""
    frappe.get_doc("Sales Invoice", docname).check_permission("read")
    rows = frappe.get_all(
        "FBR Fiscal Component Logs",
        filters={"sales_invoice": docname},
        fields=["name", "status", "datetime", "response"],
        order_by="creation desc",
        limit=1,
    )
    if not rows:
        return None
    row = rows[0]
    try:
        error = (json.loads(row.response or "{}") or {}).get("error")
    except ValueError:
        error = None
    return {"name": row.name, "status": row.status, "datetime": row.datetime, "error": error}



@frappe.whitelist()
def set_invoice_number(doctype, name, inv):
	# Don't bump `modified`: submit_invoice() still holds this draft in memory
	# and submits it right after, which would fail the timestamp check.
	frappe.db.set_value(doctype, name, "fbr_invoice_no", inv, update_modified=False)
	generate_fbr_barcode(inv, name)
	frappe.db.commit()

@frappe.whitelist()
def generate_fbr_barcode(code=None, docname=None):
	from pathlib import Path
	import os
	import qrcode

	try:
		name_tobe = docname + ".png"
		# Get the current working directory
		cwd = os.getcwd()
		print(cwd)
		f = open(cwd+"/currentsite.txt", "r")
		currentsitename = f.readline()
		check_file = Path(cwd + "/" + currentsitename + "/public/files/qrcodes/" + name_tobe)
		if not check_file.is_file():
			img = qrcode.make(code)
			img.save(cwd + "/" + currentsitename + '/public/files/qrcodes/' + name_tobe)
	except Exception as ex:
		print(ex)

@frappe.whitelist()
def update_fbr_invoice(doctype=None, docname=None):
	if doctype and docname:
		doc = frappe.get_doc(doctype, docname)
		# None for credit notes that are never sent to FBR
		resp = send_pos_invoice_fbr(doc) or {}
		# send_pos_invoice_fbr has already saved the number when FBR accepted it
		return resp.get("invoice_number") or resp.get("error")
	return 'No invoice sent to FBR, check error logs'

def update_fbr_invoice_in_background(doctype=None, docname=None):
	if doctype and docname:
		doc = frappe.get_doc(doctype, docname)
		# None for credit notes that are never sent to FBR
		resp = send_pos_invoice_fbr(doc, is_admin=True) or {}
		# send_pos_invoice_fbr has already saved the number when FBR accepted it
		return resp.get("invoice_number") or resp.get("error")
	return 'No invoice sent to FBR, check error logs'

# run a queue job for reposting to fbr for failed ones
def repost_invoices_to_fbr():
	invoices = frappe.db.sql("""
		SELECT si.name
		FROM `tabSales Invoice` si
		JOIN `tabPOS Profile` pp ON si.pos_profile = pp.name
		WHERE si.docstatus = 1
			AND (si.fbr_invoice_no IS NULL OR si.fbr_invoice_no = '' OR si.fbr_invoice_no = 'Not Available')
			AND si.pos_profile IS NOT NULL AND si.pos_profile != ''
			AND pp.pos_id IS NOT NULL AND pp.pos_id != ''
			AND pp.ntn_no IS NOT NULL AND pp.ntn_no != ''
			AND pp.pos_token IS NOT NULL AND pp.pos_token != ''
			AND pp.fbr_integration_date IS NOT NULL AND si.posting_date >= pp.fbr_integration_date
		LIMIT 20
	""", as_dict=True)

	invoices_to_fbr = []
	for inv in invoices:
		frappe.enqueue(update_fbr_invoice_in_background, queue='short', doctype="Sales Invoice", docname=inv.name)
		# frappe.enqueue(update_fbr_invoice_in_background, queue='long', doctype="Sales Invoice", docname=inv.name)
		invoices_to_fbr.append(inv.name)

	invoices_str = ", ".join(invoices_to_fbr)
	if invoices_to_fbr:
		info_msg = f"<h2>Queued background job for reposting to FBR:</h2>\n{invoices_str}"
		frappe.log_error(info_msg, "FBR Reposting Log")


# fbr_invoice_no values that mean the invoice has not been fiscalized yet
FBR_INVOICE_NOT_SET = (None, "", "Not Available")


@frappe.whitelist()
def send_to_fbr(docname):
	"""Send a submitted Sales Invoice that has no FBR Invoice No to FBR.

	Called from the "Send to FBR" button, which is shown only for companies
	with FBR Integration enabled.
	"""
	doc = frappe.get_doc("Sales Invoice", docname)
	doc.check_permission("submit")

	if doc.docstatus != 1:
		frappe.throw(_("Only submitted Sales Invoices can be sent to FBR."))

	if not frappe.db.get_value("Company", doc.company, "is_fbr_integration"):
		frappe.throw(_("FBR Integration is not enabled for Company {0}.").format(doc.company))

	if doc.return_against and not doc.is_pos:
		frappe.throw(_("Credit notes created outside POS are not sent to FBR."))

	if not doc.pos_profile:
		frappe.throw(_("Sales Invoice {0} has no POS Profile, so there are no FBR credentials to send it with.").format(doc.name))

	pos_id, pos_token = frappe.db.get_value("POS Profile", doc.pos_profile, ["pos_id", "pos_token"]) or (None, None)
	if not (pos_id and pos_token):
		frappe.throw(_("Set POS ID and POS Token on POS Profile {0} before sending to FBR.").format(doc.pos_profile))

	# Lock the row so a double click cannot fiscalize the same invoice twice.
	# The lock is held until set_invoice_number() commits the FBR response.
	current = frappe.db.get_value("Sales Invoice", doc.name, "fbr_invoice_no", for_update=True)
	if current not in FBR_INVOICE_NOT_SET:
		frappe.throw(_("Sales Invoice {0} already has FBR Invoice No {1}.").format(doc.name, current))

	# The user is already allowed to submit this invoice, so skip the
	# per-POS-Profile "FBR User" check, as the background repost job does.
	resp = send_pos_invoice_fbr(doc, is_admin=True) or {}
	invoice_number = resp.get("invoice_number")

	if not invoice_number:
		# send_pos_invoice_fbr has already committed its logs; throw rolls back.
		frappe.throw(
			_("{0}<br><br>The payload sent and FBR's full response are in FBR Fiscal Component Logs for this invoice.").format(
				frappe.utils.escape_html(resp.get("error") or _("FBR did not return an invoice number."))),
			title=_("Not accepted by FBR"),
		)

	return invoice_number
