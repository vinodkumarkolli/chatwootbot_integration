"""erase_subject `reason`, held Customers kept intact, Deal anonymising, repeatable reviews.

Run from the bench `sites` folder (same credentials rules as run_erasure_scenarios.py):

    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_erasure_reasons.py development.localhost [base_url]

Fixtures are created in-process as Administrator and removed at the end. `erase_subject` is called over
REST as a throwaway user holding ONLY Cleanup Role, except in P (payment), which runs in one
transaction that is rolled back: it submits a real Sales Invoice and Payment Entry, so nothing of it
may stay.
"""

import os
import sys
import time

import frappe

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_acceptance as ra  # noqa: E402  (Client, make_user, sweep, fresh)
import run_erasure_scenarios as sc  # noqa: E402  (lead, customer, quotation, COMPANY, ITEM)

fresh = ra.fresh
ERASE, COMPANY, ITEM = sc.ERASE, sc.COMPANY, sc.ITEM
EXPIRY = "retention expiry: customer without sales records"
CLEAN_EMAIL = "zz.rsn.clean@example.com"
# what a request or withdrawal changes on a Contact that is kept (it starts with no Yes)
NO_RECORDED = {"unsubscribed", "custom_marketing_choice_at", "modified", "modified_by"}
LEAD_NO_RECORDED = {"custom_marketing_choice_at", "modified", "modified_by"}  # a Lead kept until review (it starts with no Yes)
results = []
made = []  # (doctype, name) of every fixture, in creation order


def check(label, ok, detail=""):
	ok = bool(ok)
	results.append(ok)
	print(f"[{'PASS' if ok else 'FAIL'}] {label}  {'' if ok else detail}")


# ------------------------------------------------------------------ fixtures


def track(doctype, name):
	made.append((doctype, name))
	return name


def phone(n):
	return f"+9199000001{n:02d}"


def lead(number, name, duplicate=False):
	"""`duplicate`: a second Lead on a number (the site's guard refuses a normal insert)."""
	doc = frappe.get_doc({"doctype": "CRM Lead", "first_name": name, "mobile_no": None if duplicate else number, "lead_owner": "Administrator", "status": "New"}).insert()  # fmt: skip
	if duplicate:
		frappe.db.set_value("CRM Lead", doc.name, "mobile_no", number)
	return track("CRM Lead", doc.name)


def customer(name, number=None, ctype="Individual"):
	return track("Customer", sc.customer(name, number, ctype))


def contact(name, number=None, links=(), email=None):
	body = {"doctype": "Contact", "first_name": name, "links": [{"link_doctype": d, "link_name": n} for d, n in links]}
	if number:
		body["phone_nos"] = [{"phone": number, "is_primary_mobile_no": 1}]
	if email:
		body["email_ids"] = [{"email_id": email, "is_primary": 1}]
	return track("Contact", frappe.get_doc(body).insert().name)


def address(title, number=None, links=(), email=None):
	body = {"doctype": "Address", "address_title": title, "address_type": "Shipping", "address_line1": title + " Street", "city": "Chennai", "state": "Tamil Nadu", "country": "India", "pincode": "600001", "phone": number, "email_id": email, "links": [{"link_doctype": d, "link_name": n} for d, n in links]}  # fmt: skip
	return track("Address", frappe.get_doc(body).insert().name)


def raw(doctype, name, **values):
	"""A row inserted at DB level (no hooks, no ledger)."""
	frappe.get_doc({"doctype": doctype, "name": name, **values}).db_insert()
	return track(doctype, name)


def sales_invoice(name, cust, **values):
	return raw("Sales Invoice", name, customer=cust, company=COMPANY, docstatus=1, posting_date=frappe.utils.today(), **values)


def trial_order(lead_name, ref):
	doc = frappe.get_doc({"doctype": "Trial Order", "lead": lead_name, "campaign": "SUJITHA10", "bot_ref": ref, "house_no": "1", "street": "Zzrsn St", "city": "Chennai", "pincode": "600001", "terms_accepted_at": "2026-11-19 10:00:00", "items": [{"item": ITEM, "qty": 1}]}).insert()  # fmt: skip
	return track("Trial Order", doc.name)


def deal(lead_name, status="Qualification", **values):
	return track("CRM Deal", frappe.get_doc({"doctype": "CRM Deal", "lead": lead_name, "status": status, **values}).insert().name)


def quotation(name, party_type, party, docstatus):
	sc.quotation(name, party_type, party, docstatus)
	return track("Quotation", name)


def deal_person(tag, number, contact_name):
	"""A value in every field an anonymised Deal must lose."""
	return {"first_name": tag, "last_name": "Lastname", "lead_name": tag, "email": "zzrsn.deal@example.com", "mobile_no": number, "phone": number, "salutation": "Mr", "gender": "Female", "job_title": "Zzrsn Buyer", "contact": contact_name, "next_step": f"{tag} call back", "lost_notes": f"{tag} said no"}  # fmt: skip


def lost_status():
	return frappe.get_all("CRM Deal Status", filters={"type": "Lost"}, order_by="position", pluck="name")[0]


def later_status():
	return frappe.get_all("CRM Deal Status", filters={"type": "Ongoing"}, order_by="position", pluck="name")[0]


# ------------------------------------------------------------------ looking


def snapshot(docs):
	"""Every field of every doc, ignoring Dynamic Links to CRM Leads (the one change allowed on a
	kept record, and the site links Contacts to Leads in the background)."""
	fresh()
	out = {}
	for doctype, name in docs:
		if not frappe.db.exists(doctype, name):
			out[(doctype, name)] = None
			continue
		d = frappe.get_doc(doctype, name).as_dict()
		if "links" in d:
			d["links"] = sorted((r["link_doctype"], r["link_name"]) for r in d["links"] if r["link_doctype"] != "CRM Lead")
		out[(doctype, name)] = d
	return out


def changed(before, after):
	"""{(doctype, name): {fields that differ}}"""
	out = {}
	for key, a in before.items():
		b = after[key]
		if a is None or b is None:
			if a != b:
				out[key] = {"exists"}
			continue
		diff = {f for f in set(a) | set(b) if a.get(f) != b.get(f)}
		if diff:
			out[key] = diff
	return out


def exists(doctype, name):
	fresh()
	return bool(frappe.db.exists(doctype, name))


def pairs(items):
	return {(d["doctype"], d["name"]) for d in (items or [])}


def plan_view(m, dry):
	"""The comparable part of a response, whether dry or real."""
	key = (lambda a, b: a) if dry else (lambda a, b: b)
	rows = lambda k: sorted((r["doctype"], r["name"], r.get("reason", "")) for r in m.get(k, []))  # noqa: E731
	return {
		"reason": m.get("reason"),
		"deleted": sorted(pairs(m.get(key("would_delete", "deleted")))),
		"anonymised": sorted(pairs(m.get(key("would_anonymise", "anonymised")))),
		"cancelled": sorted(pairs(m.get(key("would_cancel", "cancelled")))),
		"held": rows("held"),
		"retained": rows("retained"),
		"needs_review": rows("needs_review"),
	}


class Eraser:
	def __init__(self, client):
		self.client = client

	def call(self, number, **kw):
		time.sleep(2)  # the site's background Contact linking must finish, or the call can get 508 (retry)
		c, b = self.client.call("POST", ERASE, json={"mobile_no": number, **kw})
		return c, (b.get("message") or {}), b

	def run(self, label, number, **kw):
		"""Dry run, then the real run: the dry run changes nothing and plans what the real one does."""
		# the site's queued jobs (linking; clean-up for an earlier Lead whose number is reused) finish first
		time.sleep(4)
		docs = [d for d in made if exists(*d)]
		before = snapshot(docs)
		code_d, dry, body = self.call(number, dry_run=True, **kw)
		untouched = changed(before, snapshot(docs))
		check(f"{label} dry run: 200 and changes nothing", code_d == 200 and dry.get("dry_run") and not untouched, f"{code_d} {untouched} {ra.short(body)}")  # fmt: skip
		code, m, body = self.call(number, **kw)
		a, b = plan_view(dry, True), plan_view(m, False)
		check(f"{label} real run: 200 and matches the dry run", code == 200 and a == b, f"{code} dry={a} real={b} {ra.short(body)}")  # fmt: skip
		return m


# ------------------------------------------------------------------ scenarios


def held_each_reason(era):
	for i, reason in enumerate(("request", "withdrawn", "expired")):
		print(f"\n== H held Customer, reason={reason} ==")
		P, tag, email = phone(10 + i), f"Zzrsn Held{i}", f"zzrsn.held{i}@example.com"
		ld = lead(P, tag)
		cust = customer(tag + " Customer", P)
		both = [("CRM Lead", ld), ("Customer", cust)]
		primary_c = contact(tag + " Primary", P, both, email)
		primary_a = address(tag + " Primary", P, both, email)
		invoice_c = contact(tag + " Invoice", P, both)
		invoice_a = address(tag + " Invoice", P, both)
		extra_c = contact(tag + " Extra", P, [("CRM Lead", ld)])
		# the site itself (BR-CRM-008) links a Lead's Addresses to its Customer in the background
		extra_a = address(tag + " Extra", P, both)
		order = trial_order(ld, f"TR-ZZRSNH{i}")
		frappe.db.set_value("Customer", cust, {"email_id": email, "customer_primary_contact": primary_c, "customer_primary_address": primary_a, "primary_address": f"{tag} rendered {P}"})  # fmt: skip
		si = sales_invoice(f"ZZ-RSN-SI-H{i}", cust, contact_person=invoice_c, customer_address=invoice_a, contact_mobile=P)
		frappe.db.commit()
		kept = [("Customer", cust), ("Contact", primary_c), ("Contact", invoice_c), ("Address", primary_a), ("Address", invoice_a), ("Sales Invoice", si)]  # fmt: skip
		before = snapshot(kept)
		m = era.run(f"H {reason}", P, reason=reason)
		after = snapshot(kept)
		check(f"H {reason}: echo, hold_reason, held lists the Customer and the four kept records", m.get("reason") == reason and m.get("hold_reason") == "sales records" and set(kept[:5]) <= pairs(m.get("held")) and not m.get("needs_review"), str(m)[:400])  # fmt: skip
		cu = after[("Customer", cust)]
		check(f"H {reason}: Customer enabled, phone and email unchanged", cu and not cu["disabled"] and cu["mobile_no"] == P and cu["email_id"] == email, str(cu)[:200])  # fmt: skip
		check(f"H {reason}: primary Contact and Address (on no sales document) survive", after[("Contact", primary_c)] and after[("Address", primary_a)], "")  # fmt: skip
		diff = changed(before, after)
		if reason == "expired":
			stamp = cu["custom_erasure_requested_on"]
			unsub = [after[("Contact", c)]["unsubscribed"] for c in (primary_c, invoice_c)]
			check("H expired: nothing on any kept record changed (not unsubscribed, not stamped)", not diff and not stamp and not any(unsub), str(diff))
		else:
			allowed = {("Customer", cust): {"custom_erasure_requested_on"}, ("Contact", primary_c): NO_RECORDED, ("Contact", invoice_c): NO_RECORDED}  # fmt: skip
			check(f"H {reason}: the only changes are the erasure date and the No on the Contacts", diff == allowed and str(cu["custom_erasure_requested_on"]) == frappe.utils.today(), str(diff))  # fmt: skip
		gone = [("CRM Lead", ld), ("Trial Order", order), ("Contact", extra_c), ("Address", extra_a)]
		links = frappe.db.count("Dynamic Link", {"link_doctype": "CRM Lead", "link_name": ld})
		check(f"H {reason}: Lead, Trial Order and the other Contact/Address deleted; no link to the Lead left", not any(exists(*x) for x in gone) and not links, f"links={links}")  # fmt: skip
		if reason != "expired":
			frappe.db.set_value("Customer", cust, "custom_erasure_requested_on", "2026-01-01")
			frappe.db.commit()
		code, again, _b = era.call(P, reason=reason)
		fresh()
		stamp = str(frappe.db.get_value("Customer", cust, "custom_erasure_requested_on"))
		check(f"H {reason}: second call reports held again, deletes nothing, keeps an existing date", code == 200 and set(kept[:5]) <= pairs(again.get("held")) and not again.get("deleted") and stamp == ("None" if reason == "expired" else "2026-01-01"), f"{code} {stamp} {str(again)[:200]}")  # fmt: skip


def payment_still_submits(clean_user):
	"""In-process and rolled back: real Sales Invoice -> erase_subject -> Payment Entry submits."""
	print("\n== P a Payment Entry against an open Sales Invoice still submits afterwards (rolled back) ==")
	from erpnext.accounts.doctype.payment_entry.payment_entry import get_payment_entry

	from chatwootbot_integration.api import erase_subject
	from core_customizations.core_customizations import sales_invoice as dispatch_rule

	frappe.set_user("Administrator")
	fresh()
	commit, rule = frappe.db.commit, dispatch_rule.validate_delivery_note_mandatory
	commits = []
	frappe.db.commit = lambda *a, **k: commits.append(1)  # nothing of this may persist
	dispatch_rule.validate_delivery_note_mandatory = lambda *a, **k: None  # BR-SALES-001 needs a Delivery Note

	def invoice(cust, name):
		doc = frappe.get_doc({"doctype": "Sales Invoice", "customer": cust, "company": COMPANY, "posting_date": frappe.utils.today(), "due_date": frappe.utils.today(), "items": [{"item_code": ITEM, "qty": 1, "rate": 100}]})  # fmt: skip
		doc.insert(set_name=name)
		doc.submit()
		return doc

	def pay(si, name):
		entry = get_payment_entry("Sales Invoice", si.name)
		entry.reference_no, entry.reference_date = name, frappe.utils.today()
		entry.mode_of_payment, entry.custom_collection_agent = "Cash", "Administrator"  # required on this site
		entry.insert(set_name=name)
		entry.submit()
		return entry

	try:
		for i, reason in enumerate(("request", "withdrawn", "expired")):
			P = phone(20 + i)
			cust = sc.customer(f"Zzrsn Pay{i} Customer", P)
			si = invoice(cust, f"ZZ-RSN-PAYSI-{i}")
			frappe.set_user(clean_user)
			m = erase_subject(mobile_no=P, reason=reason)
			frappe.set_user("Administrator")
			state = frappe.db.get_value("Customer", cust, ["mobile_no", "disabled"], as_dict=True)
			try:
				entry = pay(si, f"ZZ-RSN-PE-{i}")
				outcome = (entry.docstatus, frappe.db.get_value("Sales Invoice", si.name, "outstanding_amount"))
			except Exception as e:
				outcome = f"{type(e).__name__}: {str(e)[:200]}"
			check(f"P {reason}: held, enabled, phone kept; Payment Entry submits and settles the invoice", ("Customer", cust) in pairs(m["held"]) and m["reason"] == reason and not state.disabled and state.mobile_no == P and outcome == (1, 0), f"{outcome} {dict(state)}")  # fmt: skip
		# control: what the old behaviour (disabling the Customer) did to the next payment
		cust = sc.customer("Zzrsn Paycontrol Customer", phone(23))
		si = invoice(cust, "ZZ-RSN-PAYSI-C")
		frappe.db.set_value("Customer", cust, "disabled", 1)
		frappe.clear_document_cache("Customer", cust)
		frappe.local.request_cache.clear()
		try:
			pay(si, "ZZ-RSN-PE-C")
			refused = ""
		except Exception as e:
			refused = f"{type(e).__name__}: {e}"
		check("P control: with the Customer disabled (the old behaviour) the same payment is refused", "disabled" in refused.lower() or "frozen" in refused.lower(), refused[:200] or "submitted")  # fmt: skip
		print(f"   control error: {refused[:160]}")
	finally:
		frappe.db.commit, dispatch_rule.validate_delivery_note_mandatory = commit, rule
		frappe.db.rollback()
		frappe.set_user("Administrator")
	left = [n for n in ("ZZ-RSN-PAYSI-0", "ZZ-RSN-PAYSI-C") if exists("Sales Invoice", n)] + frappe.get_all("Customer", filters={"customer_name": ["like", "Zzrsn Pay%"]}, pluck="name")  # fmt: skip
	check("P rolled back: no invoice or customer left, nothing tried to commit", not left and not commits, f"{left} commits={len(commits)}")


def held_deals(era):
	print("\n== D Deals of a held Customer are anonymised, its Quotations retained ==")
	P, tag = phone(30), "Zzrsn Deals"
	ld = lead(P, tag)
	cust = customer(tag + " Customer", P)
	kept_c = contact(tag + " Kept", None, [("Customer", cust)])
	gone_c = contact(tag + " Gone", P, [("CRM Lead", ld)])
	frappe.db.set_value("Customer", cust, "customer_primary_contact", kept_c)
	converted = deal(ld, later_status(), erpnext_customer=cust, organization_name=tag + " Traders", deal_value=500, contacts=[{"contact": kept_c, "is_primary": 1}, {"contact": gone_c}])  # fmt: skip
	by_link = deal(ld)
	frappe.db.set_value("Customer", cust, "crm_deal", by_link)
	personal = deal_person(tag, P, gone_c)
	for d in (converted, by_link):
		frappe.db.set_value("CRM Deal", d, personal)
	task = track("CRM Task", frappe.get_doc({"doctype": "CRM Task", "title": tag + " call", "reference_doctype": "CRM Deal", "reference_docname": converted}).insert().name)  # fmt: skip
	note = track("FCRM Note", frappe.get_doc({"doctype": "FCRM Note", "title": tag + " note", "content": P, "reference_doctype": "CRM Deal", "reference_docname": converted}).insert().name)  # fmt: skip
	comment = raw("Comment", "ZZ-RSN-COM-D", comment_type="Comment", content=f"{tag} said {P}", reference_doctype="CRM Deal", reference_name=converted)
	q1 = quotation("ZZ-RSN-Q-D1", "CRM Deal", converted, 0)
	q2 = quotation("ZZ-RSN-Q-D2", "CRM Deal", by_link, 1)
	sales_invoice("ZZ-RSN-SI-D", cust)
	frappe.db.commit()
	quotes = snapshot([("Quotation", q1), ("Quotation", q2)])
	m = era.run("D", P, confirm_quotations=True)
	check("D no needs_review; both Deals listed as anonymised", not m.get("needs_review") and {("CRM Deal", converted), ("CRM Deal", by_link)} <= pairs(m.get("anonymised")), str(m)[:400])  # fmt: skip
	fresh()
	from chatwootbot_integration.api import PERSONAL_DEAL_FIELDS

	for d, how in ((converted, "erpnext_customer, past initial status"), (by_link, "Customer.crm_deal")):
		row = frappe.db.get_value("CRM Deal", d, PERSONAL_DEAL_FIELDS, as_dict=True)
		check(f"D Deal ({how}): every personal field cleared", row and not any(row.values()), str(row))
		check(f"D Deal ({how}): next_step and lost_notes cleared", not any(frappe.db.get_value("CRM Deal", d, ["next_step", "lost_notes"])), "")
	o = frappe.db.get_value("CRM Deal", converted, ["organization_name", "status", "deal_value"], as_dict=True)
	check("D organisation, status and amount kept", o.organization_name == tag + " Traders" and o.status == later_status() and o.deal_value == 500, str(o))  # fmt: skip
	rows = frappe.get_all("CRM Contacts", filters={"parent": converted}, fields=["contact", "full_name", "mobile_no", "idx"], order_by="idx")
	check("D contact rows: the kept Contact's row stays, the erased Contact's row is blank", rows[0].contact == kept_c and rows[0].full_name and not any(rows[1][f] for f in ("contact", "full_name", "mobile_no")), str(rows))  # fmt: skip
	check("D Task, Note and Comment of the Deal gone", not any(exists(*x) for x in (("CRM Task", task), ("FCRM Note", note), ("Comment", comment))), "")
	retained = {(r["name"], r["reason"]) for r in m.get("retained", [])}
	check("D Quotations retained and unchanged (confirm_quotations has no effect)", {(q1, "subject has a customer with sales records"), (q2, "subject has a customer with sales records")} <= retained and not changed(quotes, snapshot(list(quotes))) and not m.get("cancelled"), str(m.get("retained")))  # fmt: skip
	check("D Customer.crm_deal stays; Lead anonymised, its contact deleted", frappe.db.get_value("Customer", cust, "crm_deal") == by_link and ("CRM Lead", ld) in pairs(m.get("anonymised")) and not exists("Contact", gone_c), str(m.get("anonymised")))  # fmt: skip
	try:
		frappe.get_doc("CRM Deal", converted).save()
		saved = ""
	except Exception as e:
		saved = f"{type(e).__name__}: {e}"
	frappe.db.rollback()
	check("D the anonymised Deal can still be saved by staff", not saved, saved[:200])


def kept_quotation_blocks_a_deal(era):
	from chatwootbot_integration.api import PERSONAL_DEAL_FIELDS

	for i, reason in enumerate(("request", "expired")):
		print(f"\n== Q a kept Quotation blocks another Deal of a held subject, reason={reason} ==")
		P, tag = phone(35 + i), f"Zzrsn Blocked{i}"
		ld = lead(P, tag)
		cust = customer(tag + " Customer", P)
		gone_c = contact(tag + " Gone", P, [("CRM Lead", ld)])
		blocked = deal(ld, organization_name=tag + " Traders", deal_value=700, contacts=[{"contact": gone_c, "is_primary": 1}])  # not the Customer's
		free = deal(ld)  # nothing points at it: still deleted
		frappe.db.set_value("CRM Deal", blocked, deal_person(tag, P, gone_c))
		task = track("CRM Task", frappe.get_doc({"doctype": "CRM Task", "title": tag + " call", "reference_doctype": "CRM Deal", "reference_docname": blocked}).insert().name)  # fmt: skip
		note = track("FCRM Note", frappe.get_doc({"doctype": "FCRM Note", "title": tag + " note", "content": P, "reference_doctype": "CRM Deal", "reference_docname": blocked}).insert().name)  # fmt: skip
		comment = raw("Comment", f"ZZ-RSN-COM-Q{i}", comment_type="Comment", content=f"{tag} said {P}", reference_doctype="CRM Deal", reference_name=blocked)
		q = quotation(f"ZZ-RSN-Q-B{i}", "CRM Deal", blocked, 0)
		sales_invoice(f"ZZ-RSN-SI-B{i}", cust)
		frappe.db.commit()
		quote = snapshot([("Quotation", q)])
		m = era.run(f"Q {reason}", P, reason=reason)
		entry = [a for a in m.get("anonymised", []) if a["name"] == blocked]
		check(f"Q {reason}: the blocked Deal is anonymised (naming the Quotation), not just retained", entry and entry[0]["reason"] == "kept Quotation prevents deletion" and f"Quotation {q}" in entry[0]["referenced_by"] and blocked not in [r["name"] for r in m.get("retained", [])] and not m.get("needs_review"), str(m)[:500])  # fmt: skip
		fresh()
		row = frappe.db.get_value("CRM Deal", blocked, PERSONAL_DEAL_FIELDS, as_dict=True)
		check(f"Q {reason}: every personal field cleared, next_step and lost_notes included", row and not any(row.values()), str(row))
		o = frappe.db.get_value("CRM Deal", blocked, ["organization_name", "status", "deal_value"], as_dict=True)
		rows = frappe.get_all("CRM Contacts", filters={"parent": blocked}, fields=["contact", "full_name", "mobile_no"])
		check(f"Q {reason}: organisation, status and amount kept; the erased Contact's row is blank", o.organization_name == tag + " Traders" and o.status == "Qualification" and o.deal_value == 700 and rows and not any(v for r in rows for v in r.values()), f"{o} {rows}")  # fmt: skip
		check(f"Q {reason}: its Task, Note and Comment are gone; the other Deal is deleted", not any(exists(*x) for x in (("CRM Task", task), ("FCRM Note", note), ("Comment", comment), ("CRM Deal", free))), "")  # fmt: skip
		check(f"Q {reason}: the Quotation is retained and unchanged", {"doctype": "Quotation", "name": q, "reason": "subject has a customer with sales records"} in m.get("retained", []) and not changed(quote, snapshot([("Quotation", q)])), str(m.get("retained")))  # fmt: skip
		_c, again, _b = era.call(P, reason=reason)
		check(f"Q {reason}: second call reports held, deletes and anonymises nothing", ("Customer", cust) in pairs(again.get("held")) and not again.get("deleted") and not again.get("anonymised"), str(again)[:300])  # fmt: skip

	print("\n== L a Lost Deal with reason 'Other' gets lost_notes 'Erased' and can still be saved ==")
	P, tag = phone(37), "Zzrsn Lost"
	ld = lead(P, tag)
	cust = customer(tag + " Customer", P)
	notes = {"lost_notes": tag + " moved away", "next_step": tag + " visit"}
	other = deal(ld, lost_status(), erpnext_customer=cust, lost_reason="Other", **notes)
	reason_name = frappe.get_all("CRM Lost Reason", filters={"name": ["!=", "Other"]}, pluck="name")[0]
	named = deal(ld, lost_status(), erpnext_customer=cust, lost_reason=reason_name, **notes)
	reopened = deal(ld, erpnext_customer=cust)  # not Lost, although a reason is still filled in
	frappe.db.set_value("CRM Deal", reopened, {"lost_reason": "Other", **notes})
	sales_invoice("ZZ-RSN-SI-L", cust)
	frappe.db.commit()
	era.run("L", P)
	for d, want, label in ((other, "Erased", "Lost, reason Other"), (named, None, f"Lost, reason {reason_name}"), (reopened, None, "not Lost, reason Other")):
		fresh()
		row = frappe.db.get_value("CRM Deal", d, ["next_step", "lost_notes", "lost_reason", "erpnext_customer"], as_dict=True)
		check(f"L {label}: lost_notes = {want!r}, next_step cleared, reason and held Customer kept", (row.lost_notes or None) == want and not row.next_step and row.lost_reason and row.erpnext_customer == cust, str(row))  # fmt: skip
	for d, label in ((other, "reason Other"), (named, "another reason")):
		try:
			frappe.get_doc("CRM Deal", d).save()
			refused = ""
		except Exception as e:
			refused = str(e)
		frappe.db.rollback()
		check(f"L the anonymised Lost Deal with {label} can be saved", not refused, refused)
	_c, again, _b = era.call(P)
	check("L a second call leaves 'Erased' in place", frappe.db.get_value("CRM Deal", other, "lost_notes") in ("Erased",), str(again)[:200])  # fmt: skip


def erased_customer_leaves_no_name_on_deals(era):
	for i, (how, reason) in enumerate((("deleted", "request"), ("anonymised", "request"), ("left", "expired"))):
		print(f"\n== C a second Customer without sales records is {how} (reason={reason}) ==")
		P, tag = phone(80 + i), f"Zzrsn Second{i}"
		ld = lead(P, tag)
		held = customer(tag + " Held", P)
		second = customer(tag + " Person", P)
		blocked = deal(ld, erpnext_customer=second)  # the kept Quotation blocks it
		by_link = deal(ld, erpnext_customer=second)  # the held Customer's crm_deal, yet naming the second one
		of_held = deal(ld, erpnext_customer=held)
		frappe.db.set_value("Customer", held, "crm_deal", by_link)
		quotation(f"ZZ-RSN-Q-C{i}", "CRM Deal", blocked, 0)
		sales_invoice(f"ZZ-RSN-SI-C{i}", held)
		if how == "anonymised":  # something else points at it, so it cannot be deleted
			raw("Timesheet", f"ZZ-RSN-TS-{i}", customer=second, docstatus=0)
		frappe.db.commit()
		m = era.run(f"C {how}", P, reason=reason)
		for entry in m.get("anonymised", []):
			if entry.get("renamed_to"):
				track("Customer", entry["renamed_to"])
		fresh()
		value = lambda d: frappe.db.get_value("CRM Deal", d, "erpnext_customer") or None  # noqa: E731, B023
		check(f"C {how}: the held Customer's own Deal keeps erpnext_customer", value(of_held) == held, str(value(of_held)))
		if how == "left":
			check("C left: the Customer stays, and both Deals keep naming it", exists("Customer", second) and value(blocked) == second and value(by_link) == second and ("CRM Deal", by_link) in pairs(m.get("anonymised")), f"{value(blocked)} {value(by_link)}")  # fmt: skip
			continue
		done = ("Customer", second) in pairs(m.get("deleted" if how == "deleted" else "anonymised"))
		check(f"C {how}: the second Customer is {how} in this run", done and not exists("Customer", second), str(m)[:400])
		check(f"C {how}: erpnext_customer cleared on the blocked Deal and on the crm_deal", {("CRM Deal", blocked), ("CRM Deal", by_link)} <= pairs(m.get("anonymised")) and value(blocked) is None and value(by_link) is None, f"{value(blocked)} {value(by_link)}")  # fmt: skip
		names = frappe.db.sql("select count(*) from `tabCRM Deal` where erpnext_customer = %s", second)[0][0]
		check(f"C {how}: no Deal still names the erased Customer", not names, str(names))


def expiry_without_sales(era):
	print("\n== E expired: a Customer without sales records is left and listed ==")
	P, tag = phone(40), "Zzrsn Expiry"
	ld = lead(P, tag)
	cust = customer(tag + " Customer", P)
	both = [("CRM Lead", ld), ("Customer", cust)]
	own_c, own_a = contact(tag + " Own", P, both), address(tag + " Own", P, both)
	other_c = contact(tag + " Other", P, [("CRM Lead", ld)])
	own_deal = deal(ld, erpnext_customer=cust)
	other_deal = deal(ld)
	q = quotation("ZZ-RSN-Q-E", "Customer", cust, 1)
	order = trial_order(ld, "TR-ZZRSNE")
	frappe.db.commit()
	left = [("Customer", cust), ("Contact", own_c), ("Address", own_a), ("CRM Deal", own_deal), ("Quotation", q)]
	before = snapshot(left)
	m = era.run("E", P, reason="expired", confirm_quotations=True)
	want = [{"doctype": "Customer", "name": cust, "reason": EXPIRY}]
	check("E needs_review lists exactly the Customer with the expiry reason", m.get("needs_review") == want, str(m.get("needs_review")))
	diff = changed(before, snapshot(left))
	check("E the Customer, its Contact, Address, Deal and submitted Quotation are unchanged", not diff and not m.get("cancelled"), str(diff))
	check("E they are reported as retained", {(dt, n) for dt, n in left[1:]} <= {(r["doctype"], r["name"]) for r in m.get("retained", []) if r["reason"] == EXPIRY}, str(m.get("retained")))  # fmt: skip
	check("E the Trial Order, the other Contact and the other Deal are deleted", not any(exists(*x) for x in (("Trial Order", order), ("Contact", other_c), ("CRM Deal", other_deal))), "")  # fmt: skip
	_c, again, _b = era.call(P, reason="expired")
	check("E a second call lists the same needs_review", again.get("needs_review") == want and not again.get("deleted"), str(again)[:300])
	_c, closed, _b = era.call(P, confirm_quotations=True)
	check("E the same subject with reason=request is still erased as before", not closed.get("needs_review") and not exists("Customer", cust) and not exists("Quotation", q), str(closed)[:400])  # fmt: skip

	print("\n== E2 expired: the Customer is only reachable Lead -> Contact -> Customer ==")
	P, tag = phone(41), "Zzrsn Chain"
	ld = lead(P, tag)
	cust = customer(tag + " Customer")
	chain = contact(tag + " Nophone", None, [("CRM Lead", ld), ("Customer", cust)])
	trial_order(ld, "TR-ZZRSNE2")
	frappe.db.commit()
	before = snapshot([("CRM Lead", ld), ("Contact", chain), ("Customer", cust)])
	m = era.run("E2", P, reason="expired")
	check("E2 Lead kept unchanged and reported 'kept until review'", {"doctype": "CRM Lead", "name": ld, "reason": "kept until review"} in m.get("retained", []) and exists("CRM Lead", ld) and frappe.db.get_value("CRM Lead", ld, "mobile_no") == P, str(m.get("retained")))  # fmt: skip
	_c, again, _b = era.call(P, reason="expired")
	check("E2 a second call lists the same needs_review", m.get("needs_review") and again.get("needs_review") == m.get("needs_review"), str(again.get("needs_review")))  # fmt: skip


def repeatable_review(era):
	print("\n== R a review keeps what leads to the listed records, and nothing else ==")
	P, tag = phone(50), "Zzrsn Review"
	lead_a = lead(P, tag + " A")
	lead_b = lead(P, tag + " B", duplicate=True)
	lead_c = lead(P, tag + " C", duplicate=True)
	cust = customer(tag + " Customer")
	path_c = contact(tag + " Path", None, [("CRM Lead", lead_a), ("Customer", cust)])  # only route to the held Customer
	extra_c = contact(tag + " Extra", P, [("CRM Lead", lead_a)])
	late = deal(lead_a, later_status())
	early = deal(lead_b)  # held back by the review; only Lead B leads to it
	q = quotation("ZZ-RSN-Q-R", "CRM Lead", lead_a, 1)
	sales_invoice("ZZ-RSN-SI-R", cust)
	frappe.db.commit()
	kept = [("CRM Lead", lead_a), ("CRM Lead", lead_b), ("Contact", path_c), ("CRM Deal", late), ("CRM Deal", early), ("Quotation", q)]
	before = snapshot(kept)
	m = era.run("R", P)
	listed = [(r["doctype"], r["name"]) for r in m.get("needs_review", [])]
	check("R only the later-stage Deal is listed (a held Customer's subject Quotations are not reviewed)", listed == [("CRM Deal", late)], str(listed))
	review = {(r["doctype"], r["name"]) for r in m.get("retained", []) if r["reason"] == "kept until review"}
	check("R kept until review: the two Leads with Deals and the Contact leading to the held Customer", review == {("CRM Lead", lead_a), ("CRM Lead", lead_b), ("Contact", path_c)}, str(review))  # fmt: skip
	diff = changed(before, snapshot(kept))
	check("R those, the Deals and the Quotation are unchanged but for the No on the kept Contact and Leads", diff == {("Contact", path_c): NO_RECORDED, ("CRM Lead", lead_a): LEAD_NO_RECORDED, ("CRM Lead", lead_b): LEAD_NO_RECORDED}, str(diff))
	check("R the Lead and Contact that lead nowhere are deleted", not exists("CRM Lead", lead_c) and not exists("Contact", extra_c), "")
	_c, again, _b = era.call(P)
	check("R a second run lists the same records and still reports the Customer held", again.get("needs_review") == m.get("needs_review") and ("Customer", cust) in pairs(again.get("held")) and not again.get("deleted"), str(again)[:400])  # fmt: skip
	frappe.delete_doc("CRM Deal", late, force=True, ignore_permissions=True, delete_permanently=True)  # a person closes the case
	frappe.db.commit()
	_c, done, _b = era.call(P)
	gone = not any(exists(*x) for x in (("CRM Lead", lead_b), ("CRM Deal", early), ("Contact", path_c)))
	a_number = frappe.db.get_value("CRM Lead", lead_a, "mobile_no")  # anonymised: the retained Quotation points at it
	check("R once a person deletes the listed Deal, the next run finishes the job", not done.get("needs_review") and gone and ("CRM Lead", lead_a) in pairs(done.get("anonymised")) and not a_number and exists("Customer", cust) and exists("Quotation", q), str(done)[:500])  # fmt: skip


def messages_around_a_held_customer(era):
	print("\n== M text matching spares rows about documents that survive ==")
	P, tag = phone(60), "Zzrsn Msg"
	ld = lead(P, tag)
	cust = customer(tag + " Customer", P)
	sales_invoice("ZZ-RSN-SI-M", cust)
	issue = raw("Issue", "ZZ-RSN-ISS-1", subject=tag + " open issue", customer=cust, status="Open")

	def message(name, **ref):
		return raw("Communication", name, communication_type="Communication", communication_medium="Other", subject=tag + " message", content=f"call {P}", **ref)  # fmt: skip

	on_issue = message("ZZ-RSN-COMM-ISS", reference_doctype="Issue", reference_name=issue)
	issue_note = raw("Comment", "ZZ-RSN-COM-ISS", comment_type="Comment", content=f"{tag} number {P}", reference_doctype="Issue", reference_name=issue)
	loose = message("ZZ-RSN-COMM-LOOSE")
	dangling = message("ZZ-RSN-COMM-GONE", reference_doctype="Issue", reference_name="ZZ-RSN-NO-SUCH-ISSUE")
	on_lead = message("ZZ-RSN-COMM-LEAD", reference_doctype="CRM Lead", reference_name=ld)
	frappe.db.commit()
	m = era.run("M", P)
	check("M the Communication and Comment on the held Customer's open Issue survive", exists("Communication", on_issue) and exists("Comment", issue_note), str(m.get("purged")))  # fmt: skip
	check("M rows about the erased Lead, about no document, or a missing one are purged", not any(exists("Communication", x) for x in (loose, dangling, on_lead)), str(m.get("purged")))


def reason_argument(era):
	print("\n== A the reason argument ==")
	P = phone(70)
	ld = lead(P, "Zzrsn Argument")
	frappe.db.commit()
	_c, m, _b = era.call(P, dry_run=True)
	check("A omitted -> reason 'request' echoed", m.get("reason") == "request", str(m))
	for reason in ("request", "withdrawn", "expired"):
		_c, m, _b = era.call(P, dry_run=True, reason=reason)
		check(f"A dry run echoes reason={reason}", m.get("reason") == reason, str(m)[:200])
	messages = set()
	for bad in ("Request", "", " expired", "other", None, 7, ["expired"]):
		for dry in (True, False):
			c, m, b = era.call(P, dry_run=dry, reason=bad)
			text = str(b.get("exception", ""))
			messages.add(text)
			check(f"A reason={bad!r} dry_run={dry} -> 417 INVALID_REASON", c == 417 and "ValidationError: INVALID_REASON: " in text, f"{c} {ra.short(b)}")  # fmt: skip
	check("A nothing was erased by the refused calls", exists("CRM Lead", ld), "")
	print("   exact text:", " | ".join(sorted(messages)))
	_c, m, _b = era.call(P, reason="withdrawn")
	check("A a real run echoes the reason too", m.get("reason") == "withdrawn" and not exists("CRM Lead", ld), str(m)[:200])


# ------------------------------------------------------------------ main


def teardown():
	"""Remove what the API (rightly) left, then the audit rows that removing it by hand wrote."""
	frappe.set_user("Administrator")
	fresh()
	for doctype, name in reversed(made):
		if doctype == "Quotation":
			frappe.db.delete("Quotation Item", {"parent": name})
		if doctype in ("Quotation", "Sales Invoice", "Issue", "Communication", "Comment", "Timesheet"):
			frappe.db.delete(doctype, {"name": name})
		elif frappe.db.exists(doctype, name):
			frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, delete_permanently=True)
	frappe.delete_doc("User", CLEAN_EMAIL, force=True, ignore_permissions=True, delete_permanently=True)
	frappe.db.commit()
	columns = (("Version", "data"), ("Comment", "subject"), ("Comment", "content"), ("Deleted Document", "data"), ("Activity Log", "subject"), ("Communication", "content"), ("Integration Request", "data"), ("Error Log", "method"), ("Series", "name"))  # fmt: skip
	for table, column in columns:
		for needle in ("%Zzrsn%", "%ZZ-RSN%", "%99000001%"):
			if frappe.db.has_column(table, column):
				frappe.db.sql(f"delete from `tab{table}` where `{column}` like %s", needle)
	frappe.db.commit()


def main():
	frappe.init(site=ra.SITE, sites_path=".")
	frappe.connect()
	frappe.set_user("Administrator")
	era = Eraser(ra.Client(*ra.make_user(CLEAN_EMAIL, "Cleanup Role")))
	try:
		reason_argument(era)
		held_each_reason(era)
		payment_still_submits(CLEAN_EMAIL)
		held_deals(era)
		kept_quotation_blocks_a_deal(era)
		erased_customer_leaves_no_name_on_deals(era)
		expiry_without_sales(era)
		repeatable_review(era)
		messages_around_a_held_customer(era)
	finally:
		teardown()
	needles = ["99000001", "Zzrsn", "ZZ-RSN", "TR-ZZRSN"]
	ra.remove_known_leftovers(needles)
	left = ra.sweep(needles)
	check("full-database sweep: nothing of the test subjects left", not left, str(left)[:600])
	ra.remove_test_mails(needles)
	print(f"\n{sum(results)}/{len(results)} checks passed")
	sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
	main()
