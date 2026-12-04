# Copyright (c) 2026, Vinod Kumar K and contributors
# For license information, please see license.txt

"""Right-to-erasure for the Swarna chatbot subject.

`erase_subject` is the ONLY way to remove a chatbot subject's personal data.
A plain REST DELETE is not enough: Frappe keeps a full JSON copy of every
deleted record in `Deleted Document`, plus `Version`, `Comment`, `Activity Log`
and attached `File` rows. This method deletes the records, then purges those, and
rewrites the queued staff e-mails that can still go out and are about what was erased.

It is plan-and-execute on ONE code path: `dry_run=True` walks exactly the steps a real
run takes, but only records them. So the dry-run plan cannot drift from what a real run does.

A retention job calls it with `reason="expired"`. Nothing is scheduled here.
"""

import email
import html
import json
import re
import secrets
import time
from datetime import datetime
from email.errors import HeaderParseError
from email.header import decode_header
from email.policy import SMTP
from typing import Any
from urllib.parse import unquote

import frappe
from frappe import _
from core_customizations.core_customizations.caller_gate import last_10_digits

CLEANUP_ROLE = "Cleanup Role"
CHOICE_AT = "custom_marketing_choice_at"  # when the person gave the answer about offers a record carries
E164 = re.compile(r"^\+[1-9][0-9]{7,14}$")

# Never count as "something else references the record": the subject's own footprint, or rows
# purged below (Communication and Integration Request payloads are purged, not preserved).
NOT_BLOCKING = {
	"Trial Order",
	"Contact",
	"Address",
	"Dynamic Link",
	"Comment",
	"Version",
	"Activity Log",
	"File",
	"Deleted Document",
	"DocShare",
	"ToDo",
	"Notification Log",
	"CRM Notification",
	"View Log",
	"CRM Status Change Log",
	"Communication",
	"Communication Link",
	"Integration Request",
}
# Children of a CRM Deal that go with it.
DEAL_OWNED = {"CRM Task", "FCRM Note"}

# (doctype, reference-doctype column, reference-name column) rows to purge for every
# record the subject owned (deleted or anonymised).
REFERENCE_TABLES = [
	("Comment", "reference_doctype", "reference_name"),
	("Communication", "reference_doctype", "reference_name"),
	("Integration Request", "reference_doctype", "reference_docname"),
	("Activity Log", "reference_doctype", "reference_name"),
	("Activity Log", "timeline_doctype", "timeline_name"),
	("Activity Log", "link_doctype", "link_name"),
	("ToDo", "reference_type", "reference_name"),
	("Notification Log", "document_type", "document_name"),
	("CRM Notification", "reference_doctype", "reference_name"),
	("CRM Notification", "notification_type_doctype", "notification_type_doc"),
	("DocShare", "share_doctype", "share_name"),
	("View Log", "reference_doctype", "reference_name"),
	("File", "attached_to_doctype", "attached_to_name"),
	("Version", "ref_doctype", "docname"),
	("Deleted Document", "deleted_doctype", "deleted_name"),
]
# Tables whose rows may carry the number itself; matched on the last 10 digits. Each carries the
# columns that say which document the row is about, so held documents can be excluded.
_COMM = ("reference_doctype", "reference_name")
_INTG = ("reference_doctype", "reference_docname")
TEXT_TABLES = [
	("Deleted Document", "data", ("deleted_doctype", "deleted_name")),
	("Version", "data", ("ref_doctype", "docname")),
	("Comment", "content", _COMM),
	("Comment", "subject", _COMM),
	("Activity Log", "subject", _COMM),
	("Activity Log", "content", _COMM),
	("Communication", "content", _COMM),
	("Communication", "subject", _COMM),
	("Communication", "phone_no", _COMM),
	("Integration Request", "data", _INTG),
	("Integration Request", "output", _INTG),
	("Integration Request", "error", _INTG),
]
# Deleted through delete_doc so child rows and files on disk go too.
DELETE_VIA_DOC = {"File", "Communication"}

# Queued e-mails. The assignment e-mail to a staff user names the record and has no reference
# columns. A "Sent" row is a log and is never changed; any other status can still go out.
UNSENT_EMAIL = ("Not Sent", "Partially Sent", "Sending", "Error")
EMAIL_RECORDS = ("CRM Lead", "CRM Deal", "Trial Order", "Quotation")  # matched by document name
ERASED_EMAIL_SUBJECT = "Assignment on an erased record"
ERASED_EMAIL_BODY = "The customer record this message was about has been erased."
# the columns that are the row itself, its status, sender, recipients and message headers
EMAIL_ROW_KEPT = {"name", "owner", "modified_by", "status", "sender", "show_as_cc", "message", "message_id"}
# The second pass over rows queued while an erasure ran. It starts no sooner than this many seconds
# after the erasure, for a notice job still running on another worker (less than the 10 seconds Frappe
# holds a new row back before sending it), and reads the rows created from this many minutes before
# the erasure started.
LATE_EMAIL_WAIT = 5
LATE_EMAIL_MARGIN = 10

# Why the erasure runs. A person asked (request), withdrew consent (withdrawn), or a retention
# period ran out (expired).
REASONS = ("request", "withdrawn", "expired")
EXPIRY_REVIEW = "retention expiry: customer without sales records"
KEPT_FOR_REVIEW = "kept until review"
KEPT_WITH_SALES = "subject has a customer with sales records"
# Personal fields of a CRM Deal, and of its contact rows, cleared on every anonymised Deal.
# next_step and lost_notes are free text that can name the person.
PERSONAL_DEAL_FIELDS = [
	"email", "mobile_no", "phone", "first_name", "last_name", "lead_name", "salutation", "gender",
	"job_title", "contact", "next_step", "lost_notes",
]  # fmt: skip
PERSONAL_DEAL_CONTACT_FIELDS = ["contact", "full_name", "email", "gender", "mobile_no", "phone"]

# Legal hold: a Customer with any of these is a business record. It is kept intact and enabled,
# with the subject's Contacts/Addresses that its sales records or the Customer itself point at.
HOLD_REASON = "sales records"
HOLD_DOCTYPES = ("Sales Order", "Sales Invoice", "Delivery Note", "POS Invoice")  # linked by `customer`
HOLD_CONTACT_FIELDS = ("contact_person",)
HOLD_ADDRESS_FIELDS = ("customer_address", "shipping_address_name")

PERSONAL_LEAD_FIELDS = [
	"salutation", "middle_name", "last_name", "email", "mobile_no", "phone", "organization", "website",
	"job_title", "gender", "image", "custom_whatsapp_verified", "custom_chatwoot_contact_id",
	"custom_marketing_opt_in", "custom_marketing_choice_at", "custom_consent_at", "custom_policy_version",
	"custom_first_conversation_id", "custom_caller_preferences",
]  # fmt: skip
PERSONAL_CUSTOMER_FIELDS = [
	"mobile_no", "email_id", "website", "tax_id", "gstin", "pan", "image", "customer_details",
	"customer_primary_contact", "customer_primary_address", "primary_address", "crm_deal", "lead_name",
]  # fmt: skip


def _flag(value):
	if isinstance(value, str):
		return value.strip().lower() in ("1", "true", "yes")
	return bool(value)


@frappe.whitelist(methods=["POST"])
def erase_subject(
	mobile_no: str,
	bot_refs: list[str] | None = None,
	dry_run: bool = False,
	confirm_quotations: bool = False,
	reason: Any = "request",
):
	"""Erase the trial, enquiry and CRM data held about the subject with this E.164 number.

	`reason` is "request" (default), "withdrawn" or "expired"; anything else raises INVALID_REASON.
	The applied value is returned as `reason` in every response.

	Always: the Trial Orders, the subject's Contacts/Addresses, the CRM Lead (anonymised instead if
	something still references it), then the Deleted Document / Version / Comment / Activity Log /
	File / Communication / Integration Request rows about what was erased.

	Queued e-mails: an Email Queue row that is not "Sent" keeps its status, sender, recipients and
	headers but loses its subject, body, attachments and error, when its decoded text names a CRM
	Lead, CRM Deal, Trial Order or Quotation erased or anonymised in this run, or holds the last 10
	digits of the number and names no record of the subject that is kept. Listed in `anonymised`
	as {"doctype": "Email Queue", "name": ...}. "Sent" rows are never changed.

	A background job makes the staff notice, so it can be queued after this call has read the queue.
	A real run therefore queues a second pass for after its commit, behind the earlier jobs, which
	rewrites unsent rows naming the erased records. Those are not in this response.

	Legal hold: a Customer with any sales record (Sales Order, Sales Invoice, Delivery Note, POS
	Invoice, Payment Entry, Journal Entry, GL Entry) is a business record. It is reported under
	`held` and keeps every field and stays enabled, as do the subject's Contacts and Addresses that
	are on its sales documents or are its primary Contact/Address (but see the No below). For
	"request" and "withdrawn" `custom_erasure_requested_on` is stamped if empty; "expired" leaves
	them all untouched. The subject's Deals of that Customer are anonymised (their Tasks and Notes
	deleted) and the subject's Quotations are retained; another of the subject's Deals that a retained
	Quotation keeps from being deleted is anonymised the same way. Records that still exist and were
	not erased keep their messages and history.

	A Customer WITHOUT sales records: for "request" and "withdrawn" it is erased with the subject's
	Deals and Quotations only when safe (every Quotation draft or cancelled, every Deal at its
	initial status, Customer Type not Company); otherwise only the safe part runs and `needs_review`
	lists why. Submitted Quotations are cancelled and deleted only with `confirm_quotations=True`.
	For "expired" such a Customer is left, with its Contacts, Addresses, Deals and Quotations, and
	listed in `needs_review`.

	While `needs_review` is not empty, any Lead or Contact needed to find a listed or held-back
	record is kept (`retained`, "kept until review"), so a repeat call lists it again.

	"request" and "withdrawn" are also a No to offers. Every Contact that is held, kept for a review
	(kept until review, or linked to a Customer that waits for one) or kept for any reason while
	holding the number itself gets `custom_marketing_opt_in = 0`, `unsubscribed = 1` and
	`custom_marketing_choice_at` = the time of this call, so that an earlier Yes delivered later is
	stale. So does every CRM Lead kept until review (opt-in 0 and the time). A Contact that is only
	linked, and does not hold the number, is left as it is. "expired" and a dry run record nothing.

	`dry_run=True` changes nothing and returns {reason, would_delete, would_anonymise, would_cancel,
	held, needs_review, retained, would_purge}. One transaction, idempotent. Cleanup Role only.
	"""
	frappe.only_for(CLEANUP_ROLE)

	if reason not in REASONS:
		frappe.throw(f"INVALID_REASON: reason must be one of {', '.join(REASONS)}", frappe.ValidationError)
	mobile_no = (mobile_no or "").strip()
	if not E164.match(mobile_no):
		frappe.throw(_("mobile_no must be E.164, e.g. +919876543210"), frappe.ValidationError)
	if isinstance(bot_refs, str):
		bot_refs = json.loads(bot_refs) if bot_refs.strip() else []
	bot_refs = [r.strip() for r in (bot_refs or []) if r and r.strip()]

	ctx = _discover(mobile_no, bot_refs)
	return _process(ctx, execute=not _flag(dry_run), confirm=_flag(confirm_quotations), reason=reason)


# ----------------------------------------------------------------- finding


def _phone_match(column):
	return f"right(regexp_replace(ifnull({column}, ''), '[^0-9]', ''), 10) = %(last10)s"


def _discover(mobile_no, bot_refs):
	"""Read-only: who and what belongs to this number."""
	ctx = frappe._dict(mobile_no=mobile_no, bot_refs=bot_refs, skipped=[])
	ctx.leads = list(_find_leads(mobile_no))
	ctx.orders = _find_trial_orders(mobile_no, ctx.leads, bot_refs, ctx.skipped)
	ctx.contacts = _find_contacts(mobile_no, ctx.leads)

	# Addresses: referenced by a Trial Order, linked to a lead/contact, or carrying the number.
	addresses = set(frappe.get_all("Address", filters={"phone": mobile_no}, pluck="name"))
	for o in ctx.orders:
		address = frappe.db.get_value("Trial Order", o, "address")
		if address:
			addresses.add(address)
	for doctype, names in (("CRM Lead", ctx.leads), ("Contact", ctx.contacts)):
		addresses |= _linked_parents("Address", doctype, names)
	ctx.addresses = addresses

	# Customers: held (sales records) or plain.
	ctx.held, ctx.plain = {}, []
	for customer in _find_customers(mobile_no, ctx.contacts):
		info = _sales_records(customer)
		if info.records or info.counts:
			ctx.held[customer] = info
		else:
			ctx.plain.append(customer)

	# Deals and Quotations of the subject: its Leads' Deals, its plain Customers' Deals and Quotations.
	deals = set(frappe.get_all("CRM Deal", filters={"lead": ["in", ctx.leads]}, pluck="name")) if ctx.leads else set()
	for customer in ctx.plain:
		deals |= set(frappe.get_all("CRM Deal", filters={"erpnext_customer": customer}, pluck="name"))
		crm_deal = frappe.db.get_value("Customer", customer, "crm_deal")
		if crm_deal and frappe.db.exists("CRM Deal", crm_deal):
			deals.add(crm_deal)
	ctx.deals = {d: frappe.db.get_value("CRM Deal", d, "status") for d in sorted(deals)}
	quotations = set()
	for party_type, parties in (("CRM Deal", list(deals)), ("CRM Lead", ctx.leads), ("Customer", ctx.plain)):
		if parties:
			quotations |= set(
				frappe.get_all("Quotation", filters={"quotation_to": party_type, "party_name": ["in", parties]}, pluck="name")
			)
	ctx.quotations = {q: frappe.db.get_value("Quotation", q, "docstatus") for q in sorted(quotations)}
	return ctx


def _find_leads(mobile_no):
	if mobile_no.startswith("+91"):
		last10 = last_10_digits(mobile_no)
		return frappe.db.sql(
			f"select name from `tabCRM Lead` where {_phone_match('mobile_no')} or {_phone_match('phone')}",
			{"last10": last10},
			pluck=True,
		)
	return frappe.get_all("CRM Lead", or_filters={"mobile_no": mobile_no, "phone": mobile_no}, pluck="name")


def _find_contacts(mobile_no, leads):
	names = set(frappe.get_all("Contact", or_filters={"mobile_no": mobile_no, "phone": mobile_no}, pluck="name"))
	names |= set(frappe.get_all("Contact Phone", filters={"phone": mobile_no, "parenttype": "Contact"}, pluck="parent"))
	if mobile_no.startswith("+91"):
		last10 = last_10_digits(mobile_no)
		names |= set(
			frappe.db.sql(
				f"""select name from `tabContact` where {_phone_match('mobile_no')} or {_phone_match('phone')}
				    union select parent from `tabContact Phone`
				    where parenttype = 'Contact' and {_phone_match('phone')}""",
				{"last10": last10},
				pluck=True,
			)
		)
	names |= _linked_parents("Contact", "CRM Lead", leads)
	return names


def _linked_parents(parenttype, link_doctype, link_names):
	if not link_names:
		return set()
	return set(
		frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": parenttype, "link_doctype": link_doctype, "link_name": ["in", list(link_names)]},
			pluck="parent",
		)
	)


def _find_trial_orders(mobile_no, leads, bot_refs, skipped):
	orders = set()
	if leads:
		orders |= set(frappe.get_all("Trial Order", filters={"lead": ["in", list(leads)]}, pluck="name"))
	orders |= set(frappe.get_all("Trial Order", filters={"mobile_no": mobile_no}, pluck="name"))
	for ref in bot_refs:
		name = frappe.db.get_value("Trial Order", {"bot_ref": ref}, "name")
		if not name or name in orders:
			continue  # already gone (idempotent) or already ours
		# A bot_ref from another subject must never be erased under this subject's number.
		skipped.append(ref)
	return sorted(orders)


def _find_customers(mobile_no, contacts):
	names = set()
	if mobile_no.startswith("+91"):
		names |= set(
			frappe.db.sql(
				f"select name from `tabCustomer` where {_phone_match('mobile_no')}",
				{"last10": last_10_digits(mobile_no)},
				pluck=True,
			)
		)
	else:
		names |= set(frappe.get_all("Customer", filters={"mobile_no": mobile_no}, pluck="name"))
	if contacts:
		names |= set(
			frappe.get_all(
				"Dynamic Link",
				filters={"parenttype": "Contact", "parent": ["in", list(contacts)], "link_doctype": "Customer"},
				pluck="link_name",
			)
		)
	return sorted(names)


def _sales_records(customer):
	"""What makes a Customer legally held. `records` are documents we can name (and protect);
	`counts` is the per-doctype tally, which also covers GL Entry rows (too many to list)."""
	records, counts = [], {}

	def add(doctype, names):
		if names:
			records.extend((doctype, n) for n in names)
			counts[doctype] = counts.get(doctype, 0) + len(names)

	for doctype in HOLD_DOCTYPES:  # any docstatus: a cancelled record is still a record
		add(doctype, frappe.get_all(doctype, filters={"customer": customer}, pluck="name"))
	add("Payment Entry", frappe.get_all("Payment Entry", filters={"party_type": "Customer", "party": customer}, pluck="name"))
	add(
		"Journal Entry",
		sorted(
			set(
				frappe.get_all(
					"Journal Entry Account",
					filters={"party_type": "Customer", "party": customer, "parenttype": "Journal Entry"},
					pluck="parent",
				)
			)
		),
	)
	gl = frappe.db.count("GL Entry", {"party_type": "Customer", "party": customer})
	if gl:
		counts["GL Entry"] = gl
	return frappe._dict(records=records, counts=counts)


def _used_by_held_customers(held):
	"""Contact and Address names the held sales documents point at, plus each held Customer's
	primary Contact and Address."""
	contacts, addresses = set(), set()
	for customer, info in held.items():
		for doctype, name in info.records:
			meta = frappe.get_meta(doctype)
			for fields, bucket in ((HOLD_CONTACT_FIELDS, contacts), (HOLD_ADDRESS_FIELDS, addresses)):
				for field in fields:
					value = meta.has_field(field) and frappe.db.get_value(doctype, name, field)
					if value:
						bucket.add(value)
		contacts.add(frappe.db.get_value("Customer", customer, "customer_primary_contact"))
		addresses.add(frappe.db.get_value("Customer", customer, "customer_primary_address"))
	return contacts - {None, ""}, addresses - {None, ""}


def _initial_deal_status():
	if frappe.db.exists("CRM Deal Status", "Qualification"):
		return "Qualification"  # what CRM Deal.validate_status gives a new Deal
	rows = frappe.get_all("CRM Deal Status", filters={"type": "Open"}, order_by="position", pluck="name")
	return rows[0] if rows else None


def _review_reasons(quotations, deals, customers):
	"""[(doctype, name, reason, clearable_by_confirm)] - why a human should look first."""
	reasons = []
	for name, docstatus in quotations.items():
		if docstatus == 1:
			reasons.append(("Quotation", name, "submitted Quotation", True))
	initial = _initial_deal_status()
	for name, status in deals.items():
		if status != initial:
			reasons.append(("CRM Deal", name, f"Deal past its initial status ({status})", False))
	for customer in customers:
		if frappe.db.get_value("Customer", customer, "customer_type") == "Company":
			reasons.append(("Customer", customer, "Customer Type is Company", False))
	return reasons


# ------------------------------------------------------------- the plan


def _plan(ctx, confirm, reason):
	"""Read-only: decide what happens to each discovered record, before anything is touched."""
	P = frappe._dict()
	expired = reason == "expired"

	used_contacts, used_addresses = _used_by_held_customers(ctx.held)
	P.keep = {"Contact": ctx.contacts & used_contacts, "Address": ctx.addresses & used_addresses}

	def customer_values(customers, field):
		return {frappe.db.get_value("Customer", c, field) for c in customers} - {None, ""}

	def deals_of(customers, deals):
		by_crm_deal = customer_values(customers, "crm_deal")
		return {d for d in deals if d in by_crm_deal or frappe.db.get_value("CRM Deal", d, "erpnext_customer") in customers}

	P.held_deals = deals_of(set(ctx.held), ctx.deals)

	# Retention expiry never erases a Customer without sales records, nor what is its.
	P.left = {dt: set() for dt in ("Customer", "Contact", "Address", "CRM Deal", "Quotation")}
	if expired and ctx.plain:
		P.left["Customer"] = set(ctx.plain)
		for doctype, names, primary in (
			("Contact", ctx.contacts, "customer_primary_contact"),
			("Address", ctx.addresses, "customer_primary_address"),
		):
			theirs = _linked_parents(doctype, "Customer", ctx.plain) | customer_values(ctx.plain, primary)
			P.left[doctype] = (names & theirs) - P.keep[doctype]
		P.left["CRM Deal"] = deals_of(P.left["Customer"], set(ctx.deals) - P.held_deals)
		for name in ctx.quotations:
			q = frappe.db.get_value("Quotation", name, ["quotation_to", "party_name"], as_dict=True)
			if q.party_name in P.left.get(q.quotation_to, ()):
				P.left["Quotation"].add(name)

	# What today's rules apply to. With a held Customer the subject's Quotations are all kept.
	P.erase_quotations = {} if ctx.held else {q: s for q, s in ctx.quotations.items() if q not in P.left["Quotation"]}
	P.erase_deals = {d: s for d, s in ctx.deals.items() if d not in P.held_deals and d not in P.left["CRM Deal"]}
	P.erase_customers = [] if expired else list(ctx.plain)

	# --- is it safe to erase them?
	reasons = _review_reasons(P.erase_quotations, P.erase_deals, P.erase_customers)
	blocking = [r for r in reasons if not r[3]]
	confirmable = [r for r in reasons if r[3]]
	P.proceed = not blocking and (not confirmable or confirm)
	P.needs_review = []
	if not P.proceed:
		P.needs_review = [
			{"doctype": dt, "name": n, "reason": why, **({"clear_with": "confirm_quotations=True"} if ok else {})}
			for dt, n, why, ok in reasons
		]
	P.needs_review += [{"doctype": "Customer", "name": c, "reason": EXPIRY_REVIEW} for c in sorted(P.left["Customer"])]

	# --- Contacts and Addresses: delete unless something else uses them
	erasing = P.erase_customers if P.proceed else []
	ignore_links = {("CRM Lead", x) for x in ctx.leads} | {("Customer", x) for x in [*ctx.held, *erasing]}
	P.linked, deletable = {}, set()
	for doctype, names in (("Address", ctx.addresses), ("Contact", ctx.contacts)):
		for name in sorted(names - P.keep[doctype] - P.left[doctype]):
			others = _other_links(doctype, name, ignore_links)
			if others:
				P.linked[(doctype, name)] = others
			elif doctype == "Contact":
				deletable.add(name)

	# --- a review must be repeatable
	P.review = set()
	if P.needs_review:
		targets = {("Customer", c) for c in ctx.held}  # decides how its Deals and Quotations are treated
		targets |= {(r["doctype"], r["name"]) for r in P.needs_review}
		if not P.proceed:  # held back by the review: a later call must still reach these too
			targets |= {("Quotation", q) for q in P.erase_quotations}
			targets |= {("CRM Deal", d) for d in P.erase_deals}
			targets |= {("Customer", c) for c in P.erase_customers}
		P.review = _needed_to_find(ctx, targets, deletable)
	return P


def _needed_to_find(ctx, targets, deletable_contacts):
	"""A smallest set of Leads and to-be-deleted Contacts which, if kept, lets a repeat call with the
	same number still discover every target. Mirrors the paths `_discover` follows."""
	direct_contacts = _find_contacts(ctx.mobile_no, [])
	direct_customers = set(_find_customers(ctx.mobile_no, []))
	links = {c: set() for c in ctx.contacts}
	if ctx.contacts:
		for row in frappe.get_all(
			"Dynamic Link",
			filters={"parenttype": "Contact", "parent": ["in", list(ctx.contacts)]},
			fields=["parent", "link_doctype", "link_name"],
		):
			links[row.parent].add((row.link_doctype, row.link_name))
	deals = {d: frappe.db.get_value("CRM Deal", d, ["lead", "erpnext_customer"], as_dict=True) for d in ctx.deals}
	crm_deals = {c: frappe.db.get_value("Customer", c, "crm_deal") for c in ctx.plain}
	quotations = {q: frappe.db.get_value("Quotation", q, ["quotation_to", "party_name"]) for q in ctx.quotations}

	def found(kept):
		leads = {n for dt, n in kept if dt == "CRM Lead"}
		contacts = {
			c
			for c in ctx.contacts
			if (c not in deletable_contacts or ("Contact", c) in kept)
			and (c in direct_contacts or any(("CRM Lead", x) in links[c] for x in leads))
		}
		customers = direct_customers | {n for c in contacts for dt, n in links[c] if dt == "Customer"}
		plain = customers & set(ctx.plain)
		found_deals = {
			d
			for d, row in deals.items()
			if row.lead in leads or row.erpnext_customer in plain or d in {crm_deals[c] for c in plain}
		}
		parties = {"CRM Lead": leads, "CRM Deal": found_deals, "Customer": plain}
		out = {("Customer", c) for c in customers} | {("CRM Deal", d) for d in found_deals}
		return out | {("Quotation", q) for q, (to, party) in quotations.items() if party in parties.get(to, ())}

	candidates = [("CRM Lead", x) for x in sorted(ctx.leads)] + [("Contact", c) for c in sorted(deletable_contacts)]
	kept = set(candidates)
	targets = targets & found(kept)
	for node in candidates:  # drop whatever is not the only way to something
		if targets <= found(kept - {node}):
			kept.discard(node)
	return kept


# ---------------------------------------------------------- references


def _references(target_doctype, target_name):
	"""(doctype, name) of every document that Links / Dynamic-Links to the target."""
	found = set()
	link_fields = frappe.get_all(
		"DocField", filters={"fieldtype": "Link", "options": target_doctype}, fields=["parent", "fieldname"]
	)
	link_fields += [
		{"parent": d.dt, "fieldname": d.fieldname}
		for d in frappe.get_all(
			"Custom Field", filters={"fieldtype": "Link", "options": target_doctype}, fields=["dt", "fieldname"]
		)
	]
	for f in link_fields:
		for ref in _rows(f["parent"], f"`{f['fieldname']}` = %s", (target_name,)):
			found.add(ref)

	dyn = frappe.get_all("DocField", filters={"fieldtype": "Dynamic Link"}, fields=["parent", "fieldname", "options"])
	dyn += [
		{"parent": d.dt, "fieldname": d.fieldname, "options": d.options}
		for d in frappe.get_all("Custom Field", filters={"fieldtype": "Dynamic Link"}, fields=["dt", "fieldname", "options"])
	]
	for f in dyn:
		if not f.get("options"):
			continue
		for ref in _rows(f["parent"], f"`{f['options']}` = %s and `{f['fieldname']}` = %s", (target_doctype, target_name)):
			found.add(ref)
	found.discard((target_doctype, target_name))
	return found


def _rows(doctype, condition, values):
	if doctype in NOT_BLOCKING or not frappe.db.table_exists(doctype):
		return []
	try:
		is_child = frappe.get_meta(doctype).istable
	except Exception:
		return []
	cols = "name, parent, parenttype" if is_child else "name, null, null"
	try:
		rows = frappe.db.sql(f"select {cols} from `tab{doctype}` where {condition}", values)
	except Exception:
		return []
	return [((r[2], r[1]) if is_child else (doctype, r[0])) for r in rows]


def _blockers(doctype, name, gone, ignore_doctypes=()):
	"""What still points at the record once everything already planned/done is gone."""
	return sorted(
		f"{dt} {n}"
		for dt, n in _references(doctype, name)
		if dt not in NOT_BLOCKING and dt not in ignore_doctypes and (dt, n) not in gone
	)


# ---------------------------------------------------------------- the run


def _process(ctx, execute, confirm, reason):
	R = {"deleted": [], "anonymised": [], "cancelled": [], "retained": [], "held": [], "needs_review": []}
	gone, owned = set(), []
	started = frappe.utils.now_datetime()

	def drop(doctype, name, **extra):
		if execute:
			frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, delete_permanently=True)
		gone.add((doctype, name))
		owned.append((doctype, name))
		R["deleted"].append({"doctype": doctype, "name": name, **extra})

	def retain(doctype, name, why):
		R["retained"].append({"doctype": doctype, "name": name, "reason": why})

	P = _plan(ctx, confirm, reason)
	R["needs_review"] = P.needs_review

	# --- 1. Trial Orders
	for name in ctx.orders:
		drop("Trial Order", name)

	# --- 2. Addresses and Contacts
	for doctype, names in (("Address", ctx.addresses), ("Contact", ctx.contacts)):
		for name in sorted(names - P.keep[doctype]):
			if name in P.left[doctype]:
				retain(doctype, name, EXPIRY_REVIEW)
			elif (doctype, name) in P.review:
				retain(doctype, name, KEPT_FOR_REVIEW)
			elif (doctype, name) in P.linked:
				owned.append((doctype, name))
				retain(doctype, name, "also linked to " + ", ".join(P.linked[(doctype, name)]))
			else:
				drop(doctype, name)
	# whatever survives must not point at a Lead that is about to be erased
	erased_leads = [x for x in ctx.leads if ("CRM Lead", x) not in P.review]
	if execute and erased_leads:
		for doctype, names in (("Address", ctx.addresses), ("Contact", ctx.contacts)):
			survivors = [n for n in names if (doctype, n) not in gone]
			if survivors:
				_unlink_leads(doctype, survivors, erased_leads)

	def blank_deal(name, why, **extra):
		"""Anonymise a Deal that stays: its Tasks and Notes go, and its history is purged."""
		for dt, child in sorted(ref for ref in _references("CRM Deal", name) if ref[0] in DEAL_OWNED):
			drop(dt, child)
		if execute:
			contacts = {n for dt, n in gone | P.review if dt == "Contact"}
			_anonymise_deal(name, contacts, P.erase_customers if P.proceed else [])
		owned.append(("CRM Deal", name))
		R["anonymised"].append({"doctype": "CRM Deal", "name": name, "reason": why, **extra})

	# --- Deals of a held Customer: anonymised, never reviewed
	for name in sorted(P.held_deals):
		blank_deal(name, "deal of a customer with sales records")

	# --- records left as they are
	if ctx.held:
		for name in sorted(ctx.quotations):
			retain("Quotation", name, KEPT_WITH_SALES)
	for doctype in ("CRM Deal", "Quotation"):
		for name in sorted(P.left[doctype]):
			if not (ctx.held and doctype == "Quotation"):
				retain(doctype, name, EXPIRY_REVIEW)

	if P.proceed:
		_erase_quotations_deals_customers(P, R, gone, owned, drop, blank_deal if ctx.held else None, execute)

	# --- 6. Leads: delete, or anonymise if something else still points at them
	for lead in ctx.leads:
		if ("CRM Lead", lead) in P.review:
			retain("CRM Lead", lead, KEPT_FOR_REVIEW)
			continue
		blockers = _blockers("CRM Lead", lead, gone)
		owned.append(("CRM Lead", lead))
		if blockers:
			if execute:
				_anonymise_lead(lead)
			R["anonymised"].append({"doctype": "CRM Lead", "name": lead, "referenced_by": blockers})
		else:
			drop("CRM Lead", lead)

	# --- 7. held side
	if ctx.held:
		_finish_hold(ctx, P.keep, R, execute, reason)
	if execute and reason != "expired":
		contacts = P.keep["Contact"] | {n for dt, n in P.review if dt == "Contact"}
		if not P.proceed:  # kept for the review too, though `retained` says "also linked to" the Customer
			contacts |= _linked_parents("Contact", "Customer", P.erase_customers) & ctx.contacts
		contacts |= ctx.contacts & _find_contacts(ctx.mobile_no, [])  # a kept Contact holding the number, whatever else it links to
		_record_erasure_no(contacts, {n for dt, n in P.review if dt == "CRM Lead"}, started)

	# --- 8. purge LAST: deleting the records above can itself write Comment/Version/feed rows
	protected = set(P.review)
	protected |= {(dt, n) for group in (P.keep, P.left) for dt, names in group.items() for n in names}
	for customer, info in ctx.held.items():
		protected |= {("Customer", customer), *info.records}
	erased = set(gone)
	for entry in R["anonymised"]:
		erased.add((entry["doctype"], entry["name"]))
		if entry.get("renamed_to"):
			erased.add((entry["doctype"], entry["renamed_to"]))
	subject = _subject_records(ctx)  # before the purge adds the messages it removes to `erased`
	erased_records = sorted((dt, n) for dt, n in erased if dt in EMAIL_RECORDS)
	erased_names = {n for _doctype, n in erased_records}
	kept_names = {n for dt, n in subject - erased}
	purged = _purge(owned, ctx.mobile_no, ctx.bot_refs, protected, erased, bool(ctx.held), execute)
	# --- 9. queued e-mails, after everything else so that rows this run queues itself are seen too
	for name in _anonymise_emails(ctx.mobile_no, erased_names, kept_names, execute):
		R["anonymised"].append({"doctype": "Email Queue", "name": name})
	if execute and erased_records:
		# record names only: nothing personal goes into the job queue
		frappe.enqueue(
			"chatwootbot_integration.api._anonymise_late_emails",
			queue="default",  # the queue of the notice jobs: the ones already waiting run first
			enqueue_after_commit=True,
			records=erased_records,
			started=str(started),
			finished=str(frappe.utils.now_datetime()),
		)
	return _result(R, ctx, purged, execute, reason)


def _subject_records(ctx):
	"""Every record this call knows to be the subject's, with a held Customer's own records: once
	the Lead is gone, a repeat call may no longer find them through the number."""
	used_contacts, used_addresses = _used_by_held_customers(ctx.held)
	deals, quotations = set(ctx.deals), set(ctx.quotations)
	for customer in ctx.held:
		theirs = set(frappe.get_all("CRM Deal", filters={"erpnext_customer": customer}, pluck="name"))
		theirs |= {frappe.db.get_value("Customer", customer, "crm_deal")} - {None, ""}
		deals |= theirs
		for party_type, parties in (("Customer", [customer]), ("CRM Deal", list(theirs))):
			if parties:
				filters = {"quotation_to": party_type, "party_name": ["in", parties]}
				quotations |= set(frappe.get_all("Quotation", filters=filters, pluck="name"))
	groups = (
		("CRM Lead", ctx.leads),
		("Trial Order", ctx.orders),
		("CRM Deal", deals),
		("Quotation", quotations),
		("Contact", ctx.contacts | used_contacts),
		("Address", ctx.addresses | used_addresses),
		("Customer", [*ctx.held, *ctx.plain]),
	)
	records = {(doctype, name) for doctype, names in groups for name in names}
	for info in ctx.held.values():
		records |= set(info.records)
	return records


def _result(R, ctx, purged, execute, reason):
	out = {"reason": reason, "skipped_bot_refs": ctx.skipped, "retained": R["retained"]}
	if execute:
		out.update(deleted=R["deleted"], anonymised=R["anonymised"], purged=purged)
		if R["cancelled"]:
			out["cancelled"] = R["cancelled"]
		if R["held"]:
			out["held"] = R["held"]
		if R["needs_review"]:
			out["needs_review"] = R["needs_review"]
	else:
		out.update(
			dry_run=True,
			would_delete=R["deleted"],
			would_anonymise=R["anonymised"],
			would_cancel=R["cancelled"],
			held=R["held"],
			needs_review=R["needs_review"],
			would_purge=purged,  # rows that exist now; the deletions themselves add Deleted Document/Version rows that a real run also purges
		)
	if R["held"]:
		out["hold_reason"] = HOLD_REASON
	return out


def _other_links(doctype, name, ignore_links):
	rows = frappe.db.sql(
		"""select link_doctype, link_name from `tabDynamic Link` where parenttype = %s and parent = %s""",
		(doctype, name),
		as_dict=True,
	)
	return [f"{r.link_doctype} {r.link_name}" for r in rows if (r.link_doctype, r.link_name) not in ignore_links]


def _unlink_leads(doctype, names, leads):
	frappe.db.sql(
		"""delete from `tabDynamic Link` where parenttype = %s and parent in %s
		   and link_doctype = 'CRM Lead' and link_name in %s""",
		(doctype, tuple(names), tuple(leads)),
	)


def _erase_quotations_deals_customers(P, R, gone, owned, drop, blank_deal, execute):
	"""`blank_deal` is given when a Customer is held, and so the subject's Quotations are kept."""
	# --- 3. Quotations: drafts and cancelled go; submitted only with confirm_quotations
	for name, docstatus in P.erase_quotations.items():
		blockers = _blockers("Quotation", name, gone)
		if blockers:
			R["retained"].append({"doctype": "Quotation", "name": name, "reason": "referenced by " + ", ".join(blockers)})
			continue
		try:
			if docstatus == 1:
				if execute:
					quotation = frappe.get_doc("Quotation", name)
					quotation.flags.ignore_permissions = True
					quotation.cancel()
				R["cancelled"].append({"doctype": "Quotation", "name": name})
			drop("Quotation", name, docstatus=docstatus)
		except Exception as e:  # report, do not abort the whole erasure
			R["retained"].append({"doctype": "Quotation", "name": name, "reason": f"{type(e).__name__}: {str(e)[:160]}"})

	# --- 4. Deals (with their own Tasks and Notes)
	erasing = {("Customer", c) for c in P.erase_customers}
	for name in P.erase_deals:
		owned_children = {ref for ref in _references("CRM Deal", name) if ref[0] in DEAL_OWNED}
		blockers = _blockers("CRM Deal", name, gone | erasing, ignore_doctypes=DEAL_OWNED)
		if blank_deal and any(b.startswith("Quotation ") for b in blockers):
			blank_deal(name, "kept Quotation prevents deletion", referenced_by=blockers)
			continue
		if blockers:
			R["retained"].append({"doctype": "CRM Deal", "name": name, "reason": "referenced by " + ", ".join(blockers)})
			continue
		if execute:
			frappe.db.sql("update `tabCustomer` set crm_deal = null where crm_deal = %s", name)
		for dt, child in sorted(owned_children):
			drop(dt, child)
		drop("CRM Deal", name)

	# --- 5. Customers without sales records: delete, or anonymise if something else still points at them
	for customer in P.erase_customers:
		blockers = _blockers("Customer", customer, gone)
		owned.append(("Customer", customer))
		if blockers:
			new_name = _anonymise_customer(customer) if execute else None
			if new_name:
				owned.append(("Customer", new_name))
			R["anonymised"].append(
				{"doctype": "Customer", "name": customer, **({"renamed_to": new_name} if new_name else {}), "referenced_by": blockers}
			)
		else:
			drop("Customer", customer)


def _anonymise_lead(lead):
	meta = frappe.get_meta("CRM Lead")
	values = {f: None for f in PERSONAL_LEAD_FIELDS if meta.has_field(f)}
	values.update({k: "Erased" for k in ("first_name", "lead_name", "title") if meta.has_field(k)})
	for f in ("custom_whatsapp_verified", "custom_marketing_opt_in"):
		if meta.has_field(f):
			values[f] = 0
	frappe.db.set_value("CRM Lead", lead, values, update_modified=False)
	# the denormalised JSON columns hold comment text and names
	for column in ("_comments", "_assign", "_liked_by", "_user_tags"):
		if frappe.db.has_column("CRM Lead", column):
			frappe.db.sql(f"update `tabCRM Lead` set `{column}` = null where name = %s", lead)


def _anonymise_deal(deal, erased_contacts, erased_customers):
	"""Blank the person on a Deal, keeping organisation, status and amounts. A contact row stays as
	it is only when its Contact survives this erasure. `erpnext_customer` is cleared when that
	Customer is erased in this run: its ID is usually the person's name."""
	meta = frappe.get_meta("CRM Deal")
	row = frappe.db.get_value("CRM Deal", deal, ["status", "lost_reason", "erpnext_customer"], as_dict=True)
	values = {f: None for f in PERSONAL_DEAL_FIELDS if meta.has_field(f)}
	# the CRM refuses to save a Lost Deal with reason "Other" and no notes
	if row.lost_reason == "Other" and frappe.db.get_value("CRM Deal Status", row.status, "type") == "Lost":
		values["lost_notes"] = "Erased"
	if row.erpnext_customer in erased_customers:
		values["erpnext_customer"] = None
	frappe.db.set_value("CRM Deal", deal, values, update_modified=False)
	for row in frappe.get_all("CRM Contacts", filters={"parenttype": "CRM Deal", "parent": deal}, fields=["name", "contact"]):
		if row.contact and row.contact not in erased_contacts and frappe.db.exists("Contact", row.contact):
			continue
		frappe.db.set_value(
			"CRM Contacts", row.name, {f: None for f in PERSONAL_DEAL_CONTACT_FIELDS}, update_modified=False
		)
	for column in ("_comments", "_assign", "_liked_by", "_user_tags"):
		if frappe.db.has_column("CRM Deal", column):
			frappe.db.sql(f"update `tabCRM Deal` set `{column}` = null where name = %s", deal)


def _anonymise_customer(customer):
	"""Customer that cannot be deleted: blank it, disable it, rename the document so the person's
	name is not the record's id. Returns the new name (or None if the rename was refused)."""
	meta = frappe.get_meta("Customer")
	values = {f: None for f in PERSONAL_CUSTOMER_FIELDS if meta.has_field(f)}
	values.update({"customer_name": "Erased", "disabled": 1})
	if meta.has_field("custom_erasure_requested_on"):
		values["custom_erasure_requested_on"] = frappe.utils.today()
	frappe.db.set_value("Customer", customer, values, update_modified=False)
	for column in ("_comments", "_assign", "_liked_by", "_user_tags"):
		if frappe.db.has_column("Customer", column):
			frappe.db.sql(f"update `tabCustomer` set `{column}` = null where name = %s", customer)
	from frappe.model.rename_doc import rename_doc

	try:
		new_name = _erasure_name()
		for _attempt in range(5):  # 48 random bits: a clash is vanishingly rare, but never overwrite
			if not frappe.db.exists("Customer", new_name):
				break
			new_name = _erasure_name()
		rename_doc("Customer", customer, new_name, force=True, ignore_permissions=True, show_alert=False)
		return new_name
	except Exception:
		return None


ERASED_NAME = re.compile(r"^Erased-[0-9a-f]{12}$")


def _erasure_name():
	"""`Erased-` + 12 random hex characters (48 bits from the OS CSPRNG).

	Deliberately takes NO input: it is not derived from the name, phone, address or any other value of
	the person, so there is nothing to reverse and no salt/secret to protect."""
	return f"Erased-{secrets.token_hex(6)}"


# ----------------------------------------------------------------- legal hold


def _finish_hold(ctx, keep, R, execute, reason):
	"""A held Customer and its kept Contact/Address stay as they are, and enabled. A request or a
	withdrawal is dated on the Customer, once (`_record_erasure_no` marks the Contacts); retention
	expiry records nothing."""
	if execute and reason != "expired":
		for customer in ctx.held:
			if not frappe.db.get_value("Customer", customer, "custom_erasure_requested_on"):
				frappe.db.set_value(
					"Customer", customer, "custom_erasure_requested_on", frappe.utils.today(), update_modified=False
				)
	for customer, info in ctx.held.items():
		R["held"].append({"doctype": "Customer", "name": customer, "sales_records": info.counts})
	for doctype, names in keep.items():
		for name in sorted(names):
			R["held"].append(
				{"doctype": doctype, "name": name, "reason": "used by held sales documents or primary of a held Customer"}
			)


def _record_erasure_no(contacts, leads, at):
	"""A request or withdrawal is a No to offers, dated `at`: `set_marketing_choice` then treats any
	earlier Yes as stale. `modified` changes too, so that a form opened before cannot undo it."""
	for name in sorted(contacts):
		frappe.db.set_value("Contact", name, {"custom_marketing_opt_in": 0, "unsubscribed": 1, CHOICE_AT: at})
	for name in sorted(leads):
		frappe.db.set_value("CRM Lead", name, {"custom_marketing_opt_in": 0, CHOICE_AT: at})


# ---------------------------------------------------------------- purging


def _purge(owned, mobile_no, bot_refs, protected, erased, spare_survivors, execute):
	"""Remove (or, in a dry run, count) the audit/communication rows about what the subject owned.

	Matching the number as text never removes a row about a `protected` record. With
	`spare_survivors` (a Customer is held) it also spares every row pointing to a document that
	still exists and is not in `erased`."""
	purged = {}

	def count(doctype, n):
		if n:
			purged[doctype] = purged.get(doctype, 0) + n

	owned = list(dict.fromkeys(owned))
	for doctype, ref_dt, ref_name in REFERENCE_TABLES:
		if not frappe.db.table_exists(doctype):
			continue
		for dt, name in owned:
			count(doctype, _purge_rows(doctype, f"`{ref_dt}` = %s and `{ref_name}` = %s", [dt, name], execute, erased))
	# Frappe's "Deleted" feed Comment has no reference_name; its subject is the doctype and the id,
	# and a Customer's id is usually the person's name
	for dt, name in owned:
		if dt == "Customer":
			condition = "comment_type = 'Deleted' and reference_doctype = %s and subject in (%s, %s)"
			count("Comment", _purge_rows("Comment", condition, [dt, f"{dt} {name}", f"{_(dt)} {name}"], execute, erased))
	# Communications can also be tied to a record only through their Communication Link rows
	for dt, name in owned:
		names = frappe.db.sql(
			"select distinct parent from `tabCommunication Link` where parenttype = 'Communication' and link_doctype = %s and link_name = %s",
			(dt, name),
			pluck=True,
		)
		count("Communication", _remove_named("Communication", names, execute, erased))

	# Naming-series counters keyed on a Contact/Address name carry the person's name too
	# (e.g. `Ravi Kumar-Shipping`). Drop the counter only when no other record still uses that key.
	for dt, name in owned:
		if dt in ("Contact", "Address"):
			key = re.sub(r"-\d+$", "", name)
			if not frappe.db.sql(f"select 1 from `tab{dt}` where name like %s limit 1", (key + "%",)):
				count("Series", _purge_rows("Series", "`name` in (%s, %s)", [key, key + "-"], execute, erased))

	# Contact and Address names embed the person's name; Frappe's "Deleted" feed Comment
	# for them carries that name in its text and has no reference_name to match on.
	needles = [last_10_digits(mobile_no) or mobile_no, *bot_refs]
	needles += [name for dt, name in owned if dt in ("Contact", "Address")]
	for doctype, column, (ref_dt, ref_name) in TEXT_TABLES:
		if not frappe.db.table_exists(doctype) or not frappe.db.has_column(doctype, column):
			continue
		for needle in needles:
			rows = frappe.db.sql(
				f"select name, `{ref_dt}`, `{ref_name}` from `tab{doctype}` where `{column}` like %s", f"%{needle}%"
			)
			names = []
			for name, dt, docname in rows:
				pointers = _pointers(doctype, name, (dt, docname))
				if any(p in protected for p in pointers):
					continue
				if spare_survivors and any(p not in erased and _document_exists(*p) for p in pointers):
					continue
				names.append(name)
			if names:
				count(doctype, _purge_rows(doctype, "`name` in %s", [tuple(names)], execute, erased))
	return purged


def _pointers(doctype, name, reference):
	"""Every (doctype, name) a message or history row says it is about."""
	pointers = [reference]
	if doctype == "Activity Log":
		row = frappe.db.get_value(doctype, name, ["timeline_doctype", "timeline_name", "link_doctype", "link_name"])
		if row:
			pointers += [row[:2], row[2:]]
	elif doctype == "Communication":
		pointers += frappe.db.sql(
			"select link_doctype, link_name from `tabCommunication Link` where parenttype = 'Communication' and parent = %s",
			name,
		)
	return [tuple(p) for p in pointers if p[0] and p[1]]


def _document_exists(doctype, name):
	if not frappe.db.exists("DocType", doctype):
		return False
	if frappe.get_meta(doctype).issingle:
		return True
	return bool(frappe.db.table_exists(doctype) and frappe.db.exists(doctype, name))


def _purge_rows(doctype, condition, values, execute, erased):
	if doctype in DELETE_VIA_DOC:
		names = frappe.db.sql(f"select name from `tab{doctype}` where {condition}", values, pluck=True)
		return _remove_named(doctype, names, execute, erased)
	n = frappe.db.sql(f"select count(*) from `tab{doctype}` where {condition}", values)[0][0]
	if n and execute:
		frappe.db.sql(f"delete from `tab{doctype}` where {condition}", values)
	return n


def _remove_named(doctype, names, execute, erased):
	n = 0
	for name in names:
		if frappe.db.exists(doctype, name):
			if execute:
				frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, delete_permanently=True)
			erased.add((doctype, name))  # rows about it are now rows about an erased record
			n += 1
	return n


# ----------------------------------------------------------- queued e-mails


def _anonymise_emails(mobile_no, erased_names, kept_names, execute):
	"""The unsent Email Queue rows about this erasure; rewritten unless this is a dry run.

	A row matches when its decoded text holds the name of an erased record, or holds the number and
	names no kept record. People's names are never matched: another person may share one."""
	digits = last_10_digits(mobile_no) or mobile_no
	about_erased, about_kept = _whole_names(erased_names), _whole_names(kept_names)

	def matches(text):
		if about_erased and about_erased.search(text):
			return True
		return digits in text and not (about_kept and about_kept.search(text))

	def holds(value):
		return digits in value or bool(about_erased and about_erased.search(value))

	candidates = frappe.db.sql(
		"select name from `tabEmail Queue` where status in %s order by creation, name", (UNSENT_EMAIL,), pluck=True
	)
	found = []
	for start in range(0, len(candidates), 200):
		for name, message in frappe.db.sql(
			"select name, message from `tabEmail Queue` where name in %s order by creation, name",
			(tuple(candidates[start : start + 200]),),
		):
			if matches(_email_text(message)) and (not execute or _rewrite_email(name, matches, holds)):
				found.append(name)
	return found


def _anonymise_late_emails(records, started, finished, wait=LATE_EMAIL_WAIT):
	"""Background job, queued by `erase_subject` for after its commit: rewrite the unsent rows that
	name an erased record and reached the queue too late for the erasure to read them.

	`records` is [(doctype, name)]. Only those names are matched, never the number: the job is given
	nothing personal. Returns the names of the rows rewritten."""
	# only what is left of the wait: jobs that have queued up behind each other do not each sleep again
	since_erasure = (frappe.utils.now_datetime() - frappe.utils.get_datetime(finished)).total_seconds()
	time.sleep(min(max(wait - since_erasure, 0), wait))
	frappe.db.commit()  # start reading afresh: see what was committed up to now
	started = frappe.utils.get_datetime(started)
	# Record names are reused. Rows queued once a new record holds the name belong to that record.
	reused = {}
	for doctype, name in records:
		created = frappe.db.get_value(doctype, name, "creation")
		if created and created > started:
			reused[name] = created
	about = _whole_names({name for _doctype, name in records})

	def holds(value):
		return bool(about.search(value))

	found = []
	for name, message, created in frappe.db.sql(
		"select name, message, creation from `tabEmail Queue` where status in %s and creation >= %s order by creation, name",
		(UNSENT_EMAIL, frappe.utils.add_to_date(started, minutes=-LATE_EMAIL_MARGIN)),
	):

		def matches(text, created=created):
			return any(n not in reused or created < reused[n] for n in about.findall(text))

		if matches(_email_text(message)) and _rewrite_email(name, matches, holds):
			found.append(name)
	return found


def _whole_names(names):
	"""A pattern finding any of these document names as a whole name: CRM-LEAD-2026-0439 is not
	found in CRM-LEAD-2026-04390, in CRM-LEAD-2026-0439-1, or in the Contact name
	`Ravi-CRM-LEAD-2026-0439`."""
	if not names:
		return None
	alternatives = "|".join(re.escape(n) for n in sorted(names, key=len, reverse=True))
	return re.compile(rf"(?<!\w)(?<!\w-)(?:{alternatives})(?!\w)(?!-\w)", re.ASCII)


def _decoded(payload, charset):
	try:
		return payload.decode(charset or "utf-8", "replace")
	except (LookupError, ValueError):  # unknown charset, or a codec that cannot "replace"
		return payload.decode("utf-8", "replace")


def _email_subject(message):
	value = re.sub(r"\r?\n(?=[ \t])", "", str(message.get("Subject") or ""))  # unfold
	try:
		chunks = decode_header(value)
	except HeaderParseError:  # one malformed row must not stop every erasure
		return value
	return "".join(_decoded(p, c) if isinstance(p, bytes) else p for p, c in chunks)


def _email_text(raw):
	"""The subject and every part of a stored message with header and transfer encodings undone.
	A LIKE on the raw column would miss a name split or encoded by them."""
	# the legacy parser: several times faster than the modern one, and every unsent row is read
	message = email.message_from_bytes((raw or "").encode("utf-8", "surrogateescape"))
	texts = [_email_subject(message)]
	for part in message.walk():
		payload = None if part.is_multipart() else part.get_payload(decode=True)
		if payload is None:
			continue
		text = _decoded(payload, part.get_content_charset())
		texts.append(text)
		if part.get_content_subtype() == "html":
			texts.append(html.unescape(text))
	text = "\n".join(texts)
	return f"{text}\n{unquote(text)}"  # links carry record names URL-encoded


def _erased_message(raw):
	"""The message with its headers, a fixed subject and a single fixed body (no other part)."""
	message = email.message_from_string(raw, policy=SMTP.clone(refold_source="none"))
	message.clear_content()
	message.preamble = message.epilogue = None
	del message["Subject"]
	message["Subject"] = ERASED_EMAIL_SUBJECT
	message.set_content(ERASED_EMAIL_BODY)
	return message.as_string()


def _rewrite_email(name, matches, holds):
	"""Lock the row, check it again, and take the erased person out of it. Status and recipients stay,
	so the e-mail is still sent. `EmailQueue.redact_message` is not used: it keeps the subject and
	commits. Returns False if the row was sent or changed meanwhile."""
	row = frappe.db.get_value("Email Queue", name, "*", as_dict=True, for_update=True)
	if not row or row.status not in UNSENT_EMAIL or not matches(_email_text(row.message)):
		return False
	old_subject = _email_subject(email.message_from_string(row.message))
	# attachments are parts added when sending; a traceback can quote the message in any encoding
	values = {"message": _erased_message(row.message), "attachments": None, "error": None}
	for column, value in row.items():
		if column not in EMAIL_ROW_KEPT and isinstance(value, str):
			if holds(value) or (old_subject and old_subject in value):
				values[column] = None
	frappe.db.set_value("Email Queue", name, values, update_modified=False)
	frappe.db.sql("update `tabEmail Queue Recipient` set error = null where parent = %s", name)
	return True


# =============================================================== upsert_lead / record_claim

SYNC_ROLES = ("CRM User Custom", "System Manager")
PINCODE = re.compile(r"^[1-9][0-9]{5}$")


class CallerBlockedError(frappe.ValidationError):
	"""The number is on the blocked list or is not an Indian number (BR-CRM-002).
	HTTP 422; the message always starts with the fixed token `CALLER_BLOCKED:`."""

	http_status_code = 422


def _gate_checked_phone(mobile_no):
	"""Permission, E.164 and BR-CRM-002 gate: returns the normalised number or raises."""
	from core_customizations.core_customizations.caller_gate import evaluate
	from core_customizations.core_customizations.phone_normalise import normalise

	frappe.has_permission("CRM Lead", "create", throw=True)
	phone = normalise((mobile_no or "").strip())
	if not E164.match(phone or ""):
		frappe.throw(_("mobile_no must be E.164, e.g. +919876543210"), frappe.ValidationError)
	gate = evaluate(phone)
	if not gate["allowed"]:
		frappe.throw(f"CALLER_BLOCKED: reason={gate['reason']}; mobile_no={phone}", CallerBlockedError)
	return phone


def _bypass():
	"""The own/assigned-records bypass: the configured Sarvam gate user ONLY."""
	from core_customizations.core_customizations.caller_gate import get_automation_user

	return frappe.session.user == get_automation_user()


def _lead_values(campaign, intent, consent_at, policy_version, chatwoot_contact_id, marketing_opt_in, whatsapp_verified):
	values = {
		"custom_campaign": campaign,
		"custom_latest_intent": intent,
		"custom_consent_at": consent_at,
		"custom_policy_version": policy_version,
		"custom_chatwoot_contact_id": chatwoot_contact_id,
		"custom_marketing_opt_in": None if marketing_opt_in is None else int(bool(int(marketing_opt_in))),
		"custom_whatsapp_verified": None if whatsapp_verified is None else int(bool(int(whatsapp_verified))),
	}
	return {k: v for k, v in values.items() if v not in (None, "")}


def _atomic(label, fn):
	"""Run `fn` so that, if it raises, everything it wrote is rolled back (a savepoint inside the
	request's own transaction). Background jobs queued by the undone writes find nothing to do."""
	frappe.db.savepoint(label)
	try:
		return fn()
	except Exception:
		frappe.db.rollback(save_point=label)
		raise


@frappe.whitelist(methods=["POST"])
def upsert_lead(
	mobile_no: str,
	first_name: str | None = None,
	last_name: str | None = None,
	lead_owner: str | None = None,
	status: str | None = None,
	campaign: str | None = None,
	intent: str | None = None,
	conversation_id: str | None = None,
	consent_at: str | None = None,
	policy_version: str | None = None,
	chatwoot_contact_id: str | None = None,
	marketing_opt_in: int | None = None,
	whatsapp_verified: int | None = None,
	with_contact: bool = False,
):
	"""Find the CRM Lead for this E.164 number, or create it. One number, one Lead.

	Reuses the Sarvam voice agent's logic rather than re-implementing it:
	- the Lead is found on the last 10 digits of `mobile_no`/`phone`, any spelling
	  (`voice_agent._find_lead`) and, like `caller_gate.lookup_by_phone`, WITHOUT the
	  own/assigned-records restriction, so a Lead owned by another user is still found
	  (a plain REST filter cannot see it) - for the configured Sarvam gate user ONLY
	  (`Sarvam Voice Agent Settings.caller_gate_automation_user`). Any other caller,
	  including holders of `CRM User Custom`, must be able to read the Lead normally,
	  otherwise `PermissionError` (and nothing is created or changed);
	- BR-CRM-002: a blocked or foreign number raises `CallerBlockedError`
	  (HTTP 422, message `CALLER_BLOCKED: reason=...; mobile_no=...`), on create and update;
	- BR-CRM-001 and the phone normalisation run as the CRM Lead's own hooks on insert.

	On create: `lead_owner` and `status` must be sent (this app invents no defaults);
	`custom_first_intent` is set from `intent` and `custom_first_conversation_id` from
	`conversation_id`, once, never overwritten later.
	On later calls: only the values sent are refreshed (latest intent, consent_at,
	policy_version, campaign, chatwoot_contact_id, marketing_opt_in, whatsapp_verified).
	`marketing_opt_in` is ignored once `set_marketing_choice` has recorded a choice on the Lead.

	`with_contact=True` also finds-or-creates the Contact for the same E.164 number and links it
	to the Lead, in the same transaction (everything is undone if either part fails).

	Returns {"name": <CRM Lead>, "created": bool, "updated_fields": [...]}; with `with_contact`
	also {"contact": <Contact>, "contact_created": bool}.
	"""
	phone = _gate_checked_phone(mobile_no)
	values = _lead_values(campaign, intent, consent_at, policy_version, chatwoot_contact_id, marketing_opt_in, whatsapp_verified)

	def work():
		result = _upsert_lead(phone, first_name, last_name, lead_owner, status, intent, conversation_id, values)
		if _flag(with_contact):
			contact, created = _ensure_contact(result["name"], phone, first_name, last_name)
			result.update(contact=contact, contact_created=created)
		return result

	return _atomic("upsert_lead", work) if _flag(with_contact) else work()


def _upsert_lead(phone, first_name, last_name, lead_owner, status, first_intent, conversation_id, values):
	from core_customizations.core_customizations.voice_agent import _find_lead

	bypass = _bypass()
	last10 = last_10_digits(phone)
	existing = _find_lead(last10)
	if existing:
		return _update_lead(existing.name, values, bypass)

	if not lead_owner or not status or not first_name:
		frappe.throw(_("first_name, lead_owner and status are required to create a Lead."), frappe.ValidationError)
	doc = frappe.get_doc(
		{
			"doctype": "CRM Lead",
			"first_name": first_name,
			"last_name": last_name,
			"mobile_no": phone,
			"lead_owner": lead_owner,
			"status": status,
			"custom_first_intent": first_intent or None,
			"custom_first_conversation_id": conversation_id or None,
			**values,
		}
	)
	try:
		doc.insert()
	except frappe.DuplicateEntryError:
		# lost a race with another call for the same number: it is now an update
		existing = _find_lead(last10)
		if existing:
			return _update_lead(existing.name, values, bypass)
		raise
	return {"name": doc.name, "created": True, "updated_fields": []}


def _update_lead(name, values, bypass):
	if not bypass and not frappe.has_permission("CRM Lead", "read", name):
		frappe.throw(_("You are not permitted to access this Lead."), frappe.PermissionError)
	doc = frappe.get_doc("CRM Lead", name)
	if doc.get(CHOICE_AT):  # a recorded choice belongs to set_marketing_choice: a sync never replaces it
		values = {f: v for f, v in values.items() if f != "custom_marketing_opt_in"}
	changed = [f for f, v in values.items() if doc.get(f) != v]
	if changed:
		for f in changed:
			doc.set(f, values[f])
		# custom_first_intent / custom_first_conversation_id are never touched here
		doc.save(ignore_permissions=bypass)
	return {"name": name, "created": False, "updated_fields": changed}


def _ensure_contact(lead, phone, first_name, last_name):
	"""The Contact for this E.164 number, linked to the Lead: found by the Sarvam lookup (last 10
	digits, any spelling) or created. Returns (name, created)."""
	from core_customizations.core_customizations.voice_agent import _find_contact

	bypass = _bypass()
	existing = _find_contact(last_10_digits(phone))
	if existing:
		linked = frappe.db.exists(
			"Dynamic Link",
			{"parenttype": "Contact", "parent": existing.name, "link_doctype": "CRM Lead", "link_name": lead},
		)
		if not linked:
			if not bypass and not frappe.has_permission("Contact", "write", existing.name):
				frappe.throw(_("You are not permitted to access this Contact."), frappe.PermissionError)
			doc = frappe.get_doc("Contact", existing.name)
			doc.append("links", {"link_doctype": "CRM Lead", "link_name": lead})
			doc.save(ignore_permissions=bypass)
		return existing.name, False

	if not first_name:
		first_name, last_name = frappe.db.get_value("CRM Lead", lead, ["first_name", "last_name"]) or (None, None)
	doc = frappe.get_doc(
		{
			"doctype": "Contact",
			"first_name": first_name or phone,
			"last_name": last_name,
			"phone_nos": [{"phone": phone, "is_primary_mobile_no": 1}],
			"links": [{"link_doctype": "CRM Lead", "link_name": lead}],
		}
	)
	doc.insert()
	return doc.name, True


# ------------------------------------------------------------------ record_claim


def _json(value, kind):
	if isinstance(value, str):
		value = json.loads(value) if value.strip() else kind()
	return value if isinstance(value, kind) else kind()


def _state_from_pincode(pincode):
	"""India Compliance's own pincode-range table (the e-Invoice master): the state when the first
	three digits belong to exactly one state, else None (the caller must send address.state)."""
	from india_compliance.gst_india.constants import STATE_PINCODE_MAPPING

	prefix = int(pincode[:3])
	states = []
	for state, rng in STATE_PINCODE_MAPPING.items():
		for lo, hi in (rng,) if isinstance(rng[0], int) else rng:
			if lo <= prefix <= hi:
				states.append(state)
	return states[0] if len(states) == 1 else None


def _norm(text):
	return " ".join((text or "").lower().split())


def _line_matches(stored, head):
	"""`stored` is `head` or `head, <more>`: how record_claim writes address_line1/2."""
	stored, head = _norm(stored), _norm(head)
	return stored == head or stored.startswith(head + ",")


def _ensure_address(lead, a, title):
	"""The Address linked to the Lead that matches pincode + house_no + street, or a new one."""
	names = frappe.get_all(
		"Dynamic Link",
		filters={"parenttype": "Address", "link_doctype": "CRM Lead", "link_name": lead},
		pluck="parent",
	)
	for row in frappe.get_all(
		"Address", filters={"name": ["in", names], "pincode": a["pincode"]}, fields=["name", "address_line1", "address_line2"]
	) if names else []:
		if _line_matches(row.address_line1, a["house_no"]) and _line_matches(row.address_line2, a["street"]):
			return row.name, False

	state = a.get("state") or _state_from_pincode(a["pincode"])
	if not state:
		frappe.throw(
			_("The state cannot be derived from pincode {0}; send address.state.").format(a["pincode"]),
			frappe.ValidationError,
		)
	doc = frappe.get_doc(
		{
			"doctype": "Address",
			"address_title": title,
			"address_type": "Shipping",
			"address_line1": ", ".join(x for x in (a["house_no"], a.get("building_name")) if x),
			"address_line2": ", ".join(x for x in (a["street"], a.get("landmark")) if x),
			"city": a["city"],
			"state": state,
			"country": "India",
			"pincode": a["pincode"],
			"links": [{"link_doctype": "CRM Lead", "link_name": lead}],
		}
	)
	doc.insert()
	return doc.name, True


def _trial_items(campaign):
	"""The Campaign's own trial pack: [{"item": custom_trial_item, "qty": 1}].

	Read with frappe.db.get_value, which ignores permissions: the calling identity needs no read
	access to Campaign. The error messages start with a fixed code and carry no personal data."""
	row = frappe.db.get_value("Campaign", campaign, ["custom_free_trial", "custom_trial_item"], as_dict=True)
	if not row:
		frappe.throw(f"CAMPAIGN_NOT_FOUND: {campaign}", frappe.ValidationError)
	if not row.custom_free_trial or not row.custom_trial_item:
		frappe.throw(f"CAMPAIGN_NO_TRIAL: {campaign}", frappe.ValidationError)
	disabled = frappe.db.get_value("Item", row.custom_trial_item, "disabled")
	if disabled is None or disabled:  # disabled since the Campaign was saved (or gone)
		frappe.throw(f"TRIAL_ITEM_DISABLED: {row.custom_trial_item}", frappe.ValidationError)
	return [{"item": row.custom_trial_item, "qty": 1}]


def _validate_claim_input(bot_ref, consent_at, address):
	"""Everything checkable without touching the database, so a bad request writes nothing."""
	if not bot_ref:
		frappe.throw(_("bot_ref is required."), frappe.ValidationError)
	if not consent_at:
		frappe.throw(_("consent_at is required."), frappe.ValidationError)
	for key in ("house_no", "street", "city", "pincode"):
		if not (address.get(key) or "").strip():
			frappe.throw(_("address.{0} is required.").format(key), frappe.ValidationError)
	if not PINCODE.match(address["pincode"]):
		frappe.throw(_("Pincode must be 6 digits and cannot start with 0."), frappe.ValidationError)


def _validate_items(items):
	if not items:
		frappe.throw(_("At least one item is required."), frappe.ValidationError)
	for i, row in enumerate(items, start=1):
		try:
			ok = bool(row.get("item")) and float(row.get("qty") or 0) > 0
		except (TypeError, ValueError):
			ok = False
		if not ok:
			frappe.throw(_("Item row {0}: item and a qty greater than 0 are required.").format(i), frappe.ValidationError)


def _claim_documents(trial_order, phone):
	row = frappe.db.get_value("Trial Order", trial_order, ["name", "lead", "address", "mobile_no"], as_dict=True)
	from core_customizations.core_customizations.voice_agent import _find_contact

	contact = _find_contact(last_10_digits(phone))
	return row, contact.name if contact else None


@frappe.whitelist(methods=["POST"])
def record_claim(
	bot_ref: str,
	mobile_no: str,
	first_name: str,
	lead_owner: str,
	status: str,
	campaign: str,
	intent: str,
	consent_at: str,
	address: dict,
	items: list | None = None,
	last_name: str | None = None,
	first_intent: str | None = None,
	chatwoot_contact_id: str | None = None,
	chatwoot_conversation_id: str | None = None,
	whatsapp_verified: int | None = None,
	marketing_opt_in: int | None = None,
	policy_version: str | None = None,
	terms_message_id: str | None = None,
	claim_message_id: str | None = None,
):
	"""Record one trial-pack claim in ONE transaction: Lead, Contact, Address, Trial Order.

	- Lead and Contact: `upsert_lead`'s logic, gate and guards (CALLER_BLOCKED behaves the same;
	  the gate user finds a Lead owned by someone else, other callers do not; first_intent and the
	  first conversation id are set only when the Lead is created).
	- Address: the one linked to the Lead that matches pincode + house_no + street, else a new one.
	  Stored as address_line1 = house_no[, building_name], address_line2 = street[, landmark]; the
	  state comes from `address.state` or, when the pincode prefix maps to exactly one state,
	  from India Compliance's pincode table.
	- Trial Order: idempotent on `bot_ref`. If it already exists the existing documents are
	  returned and NOTHING is created or changed (same bot_ref for another number is refused).
	  `items` is optional: when omitted or empty it is built from the Campaign's trial pack,
	  [{"item": Campaign.custom_trial_item, "qty": 1}] (an explicit `items` always wins). Errors
	  (417): `CAMPAIGN_NOT_FOUND: <campaign>`, `CAMPAIGN_NO_TRIAL: <campaign>` (free trial off or no
	  Item), `TRIAL_ITEM_DISABLED: <item>`. A replay never re-reads the Campaign.
	- custom_trial_order_count is kept by the Trial Order itself.

	Any failure rolls back everything this call created. Callable by CRM User Custom.

	Returns {lead, contact, address, trial_order, created: {lead, contact, address, trial_order}}.
	"""
	frappe.only_for(SYNC_ROLES)

	bot_ref = (bot_ref or "").strip()
	address = {k: (v.strip() if isinstance(v, str) else v) for k, v in _json(address, dict).items()}
	items = _json(items, list)
	_validate_claim_input(bot_ref, consent_at, address)
	phone = _gate_checked_phone(mobile_no)

	def replay():
		row, contact = _claim_documents(frappe.db.get_value("Trial Order", {"bot_ref": bot_ref}), phone)
		if last_10_digits(row.mobile_no) != last_10_digits(phone):
			frappe.throw(
				_("DUPLICATE_BOT_REF: bot_ref {0} already belongs to another subject").format(bot_ref),
				frappe.DuplicateEntryError,
			)
		return {
			"lead": row.lead,
			"contact": contact,
			"address": row.address,
			"trial_order": row.name,
			"created": {"lead": False, "contact": False, "address": False, "trial_order": False},
		}

	if frappe.db.exists("Trial Order", {"bot_ref": bot_ref}):
		return replay()

	items = items or _trial_items(campaign)  # after the replay check: a repeat never re-reads the Campaign
	_validate_items(items)
	values = _lead_values(campaign, intent, consent_at, policy_version, chatwoot_contact_id, marketing_opt_in, whatsapp_verified)

	def work():
		lead = _upsert_lead(phone, first_name, last_name, lead_owner, status, first_intent or intent, chatwoot_conversation_id, values)
		contact, contact_created = _ensure_contact(lead["name"], phone, first_name, last_name)
		addr, addr_created = _ensure_address(lead["name"], address, first_name)
		order = frappe.get_doc(
			{
				"doctype": "Trial Order",
				"lead": lead["name"],
				"campaign": campaign,
				"bot_ref": bot_ref,
				"intent": intent or None,
				"address": addr,
				"house_no": address["house_no"],
				"building_name": address.get("building_name"),
				"street": address["street"],
				"landmark": address.get("landmark"),
				"city": address["city"],
				"pincode": address["pincode"],
				"phone_verified": int(bool(int(whatsapp_verified or 0))),
				"marketing_opt_in": int(bool(int(marketing_opt_in or 0))),
				"terms_accepted_at": consent_at,
				"policy_version": policy_version,
				"terms_message_id": terms_message_id,
				"claim_message_id": claim_message_id,
				"chatwoot_conversation_id": chatwoot_conversation_id,
				"items": [{"item": r["item"], "qty": float(r["qty"])} for r in items],
			}
		).insert()
		return {
			"lead": lead["name"],
			"contact": contact,
			"address": addr,
			"trial_order": order.name,
			"created": {"lead": lead["created"], "contact": contact_created, "address": addr_created, "trial_order": True},
		}

	try:
		return _atomic("record_claim", work)
	except frappe.DuplicateEntryError:
		# another request with the same bot_ref won the race: ours is undone, return the winner's
		if frappe.db.exists("Trial Order", {"bot_ref": bot_ref}):
			return replay()
		raise


# ------------------------------------------------------------ set_marketing_choice

SYNC_USER = "automation.crm@sravie.in"  # the chatbot sync (Windmill)
CHANGED_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}")


@frappe.whitelist(methods=["POST"])
def set_marketing_choice(mobile_no: Any = None, opt_in: Any = None, changed_at: Any = None):
	"""Record a person's answer about offers on every record found for this number.

	`mobile_no` is E.164. `opt_in` is 0 or 1, otherwise `INVALID_OPT_IN: ...`. `changed_at` is when
	the person answered, site time zone, "YYYY-MM-DD HH:MM:SS", otherwise `INVALID_CHANGED_AT: ...`.
	Callers: the sync user and System Managers; anyone else gets 403.

	Records are found as `erase_subject` finds them. A No (`opt_in = 0`) goes to all of them: CRM
	Leads, their Trial Orders and those carrying the number, and Contacts carrying the number or
	linked to those Leads. A Yes goes only to those that carry the number themselves: the Leads, and
	of those Trial Orders and Contacts the ones holding it, not the ones reached through a Lead alone.

	CRM Lead `custom_marketing_opt_in`, Trial Order `marketing_opt_in`, Contact
	`custom_marketing_opt_in` and the opposite `unsubscribed` are set, with `custom_marketing_choice_at`.
	A record holding a later `custom_marketing_choice_at` is left alone and counted as stale.

	Nothing is created. The fields are written directly, so no document hook, notification or
	assignment rule runs. A record that changes gets a new `modified`, so that a form opened before
	the change cannot be saved over it.

	Returns counts only: {"leads", "trial_orders", "contacts", "stale"}.
	"""
	if frappe.session.user != SYNC_USER and "System Manager" not in frappe.get_roles():
		frappe.throw(_("You are not permitted to record marketing choices."), frappe.PermissionError)
	if type(opt_in) not in (int, str) or str(opt_in) not in ("0", "1"):  # not True/False, not 1.0
		frappe.throw("INVALID_OPT_IN: opt_in must be 0 or 1", frappe.ValidationError)
	opt_in = int(opt_in)
	mobile_no = mobile_no.strip() if isinstance(mobile_no, str) else ""
	if not E164.match(mobile_no):
		frappe.throw(_("mobile_no must be E.164, e.g. +919876543210"), frappe.ValidationError)
	changed_at = _changed_at(changed_at)

	leads = _find_leads(mobile_no)
	orders = _find_trial_orders(mobile_no, leads, [], [])
	if opt_in:  # a Yes never travels through a link to a Lead: the record must hold the number itself
		orders = _holding_number(orders, mobile_no)
	contacts = _find_contacts(mobile_no, [] if opt_in else leads)
	found = (
		("leads", "CRM Lead", leads, {"custom_marketing_opt_in": opt_in}),
		("trial_orders", "Trial Order", orders, {"marketing_opt_in": opt_in}),
		("contacts", "Contact", contacts, {"custom_marketing_opt_in": opt_in, "unsubscribed": 1 - opt_in}),
	)
	counts = {"leads": 0, "trial_orders": 0, "contacts": 0, "stale": 0}
	for key, doctype, names, values in found:
		for name in sorted(names):
			applied = _apply_choice(doctype, name, values, changed_at)
			if applied is not None:
				counts[key if applied else "stale"] += 1
	return counts


def _holding_number(orders, mobile_no):
	"""Of these Trial Orders, those whose own number is this one, matched as a Lead's number is."""
	if not orders:
		return []
	if mobile_no.startswith("+91"):
		return frappe.db.sql(
			f"select name from `tabTrial Order` where name in %(orders)s and {_phone_match('mobile_no')}",
			{"orders": tuple(orders), "last10": last_10_digits(mobile_no)},
			pluck=True,
		)
	return frappe.get_all("Trial Order", filters={"name": ["in", orders], "mobile_no": mobile_no}, pluck="name")


def _changed_at(value):
	value = value.strip() if isinstance(value, str) else ""
	if CHANGED_AT.fullmatch(value):
		try:
			return datetime.strptime(value, "%Y-%m-%d %H:%M:%S")
		except ValueError:
			pass
	frappe.throw("INVALID_CHANGED_AT: changed_at must be YYYY-MM-DD HH:MM:SS", frappe.ValidationError)


def _apply_choice(doctype, name, values, changed_at):
	"""Lock the record and set the choice unless it holds a later one. True: it now carries this
	choice; False: stale; None: no such record (an orphaned phone row)."""
	row = frappe.db.get_value(doctype, name, [CHOICE_AT, *values], as_dict=True, for_update=True)
	if not row:
		return None
	if row[CHOICE_AT] and row[CHOICE_AT] > changed_at:
		return False
	new = {**values, CHOICE_AT: changed_at}
	if any(row[field] != value for field, value in new.items()):  # a repeat writes nothing
		frappe.db.set_value(doctype, name, new)
	return True
