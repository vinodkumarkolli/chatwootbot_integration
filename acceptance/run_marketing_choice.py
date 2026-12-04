"""set_marketing_choice: acceptance tests. Synthetic data only; nothing is sent.

Run from the bench `sites` folder, with the web server running:

    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_marketing_choice.py development.localhost [base_url]

The sync user (automation.crm@sravie.in) is used in-process with frappe.set_user, through the same
handler a request uses; this repo never holds that user's secret. The refusals are made over REST with
throwaway users. With SYNC_KEY/SYNC_SECRET set, one call is also made over REST as the real sync user.
Test records are erased with erase_subject and the database is swept at the end.
"""

import os
import sys
import time
import uuid

import frappe

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_acceptance as ra  # noqa: E402
import run_erasure_scenarios as sc  # noqa: E402  (customer)

fresh = ra.fresh
METHOD = "chatwootbot_integration.api.set_marketing_choice"
SYNC = "automation.crm@sravie.in"
ITEM = "SASB-50INR-PACK-20"
TAG = uuid.uuid4().hex[:6].upper()
AT = "custom_marketing_choice_at"
T = [f"2026-11-{day} 10:00:00" for day in (20, 21, 22, 23, 24, 25)]
results, numbers, invoices = [], [], []
FIELDS = {
	"CRM Lead": ("custom_marketing_opt_in", AT),
	"Trial Order": ("marketing_opt_in", AT),
	"Contact": ("custom_marketing_opt_in", "unsubscribed", AT),
}


def check(label, ok, detail=""):
	ok = bool(ok)
	results.append(ok)
	print(f"[{'PASS' if ok else 'FAIL'}] {label}  {detail}")


def phone(n):
	number = f"+9199000003{n:02d}"
	if number not in numbers:
		numbers.append(number)
	return number


def counted(leads=0, trial_orders=0, contacts=0, stale=0):
	return {"leads": leads, "trial_orders": trial_orders, "contacts": contacts, "stale": stale}


def as_user(user, fn, *args, **kw):
	"""Run in one transaction as `user`, committing like a request does."""
	frappe.set_user(user)
	try:
		out = fn(*args, **kw)
		frappe.db.commit()
		return out
	except Exception:
		frappe.db.rollback()
		raise
	finally:
		frappe.set_user("Administrator")


def handled(user, http="POST", **args):
	"""The call through Frappe's request handler (whitelist, HTTP method, argument types)."""
	from frappe.handler import execute_cmd

	def run():
		frappe.local.request = frappe._dict(method=http)
		frappe.local.form_dict = frappe._dict(args)
		try:
			return execute_cmd(METHOD)
		finally:
			del frappe.local.request
			frappe.local.form_dict = frappe._dict()

	return as_user(user, run)


def choose(number, opt_in, changed_at, user=SYNC):
	return handled(user, mobile_no=number, opt_in=opt_in, changed_at=changed_at)


def refused(fn):
	try:
		fn()
	except Exception as e:
		return type(e).__name__, str(e)
	return None, ""


def state(doctype, name):
	fresh()
	row = frappe.db.get_value(doctype, name, list(FIELDS[doctype]), as_dict=True)
	return {k: (str(v) if k == AT and v else v) for k, v in row.items()}


def carries(doctype, name, opt_in, changed_at):
	want = {FIELDS[doctype][0]: opt_in, AT: changed_at}
	if doctype == "Contact":
		want["unsubscribed"] = 1 - opt_in
	return state(doctype, name) == want


def whole_row(doctype, name):
	fresh()
	return frappe.db.sql(f"select * from `tab{doctype}` where name = %s", name, as_dict=True)[0]


def claim(number, ref, **over):
	from chatwootbot_integration.api import record_claim

	args = dict(bot_ref=f"TR-{TAG}-{ref}", mobile_no=number, first_name="Zzoptin Person", lead_owner=SYNC, status="New",
		campaign="SUJITHA10", intent="trial_claim", consent_at=T[0], marketing_opt_in=1, items=[{"item": ITEM, "qty": 1}],
		address={"house_no": "5", "street": "Zzoptin Street", "city": "Chennai", "pincode": "600001"})  # fmt: skip
	args.update(over)
	return as_user(SYNC, record_claim, **args)


def staff_lead(number, label):
	doc = frappe.get_doc({"doctype": "CRM Lead", "first_name": f"Zzoptin {label}", "mobile_no": number, "lead_owner": "Administrator", "status": "New"})  # fmt: skip
	doc.insert()
	frappe.db.commit()
	return doc.name


def staff_contact(label, number=None, links=()):
	data = {"doctype": "Contact", "first_name": f"Zzoptin {label}", "links": [{"link_doctype": d, "link_name": n} for d, n in links]}
	if number:
		data["phone_nos"] = [{"phone": number, "is_primary_mobile_no": 1}]
	doc = frappe.get_doc(data).insert()
	frappe.db.commit()
	return doc.name


def staff_customer(label):
	name = sc.customer(f"Zzoptin {label} {TAG}", None)
	frappe.db.commit()
	return name


def totals(*doctypes):
	fresh()
	return {d: frappe.db.count(d) for d in doctypes}


# ------------------------------------------------------------------ scenarios


def both_answers():
	print("\n== A: a No, then a Yes, for a number with a Lead, a Trial Order and a Contact ==")
	P = phone(1)
	made = claim(P, "A1")
	docs = (("CRM Lead", made["lead"]), ("Trial Order", made["trial_order"]), ("Contact", made["contact"]))
	check("A setup: claim made as the sync user; Lead and Trial Order say Yes, Contact has no Yes", state(*docs[0])["custom_marketing_opt_in"] == 1 and state(*docs[1])["marketing_opt_in"] == 1 and state(*docs[2]) == {"custom_marketing_opt_in": 0, "unsubscribed": 0, AT: None}, str([state(*d) for d in docs]))  # fmt: skip

	before = {d: whole_row(*d) for d in docs}
	r = choose(P, 0, T[1])
	check("A No: counts are 1 Lead, 1 Trial Order, 1 Contact, 0 stale", r == counted(1, 1, 1), str(r))
	check("A No: all three carry the No and its time; Contact unsubscribed", all(carries(*d, 0, T[1]) for d in docs), str([state(*d) for d in docs]))
	changed = {d[0]: sorted(k for k, v in whole_row(*d).items() if before[d][k] != v) for d in docs}
	allowed = {d: {*FIELDS[d], "modified", "modified_by"} for d in FIELDS}
	check("A No: no other column changed", all(set(v) <= allowed[d] for d, v in changed.items()), str(changed))

	after = {d: whole_row(*d) for d in docs}
	again = choose(P, 0, T[1])
	check("A the same call twice: same result, and not one column written the second time", again == r and {d: whole_row(*d) for d in docs} == after, str(again))

	r = choose(P, 1, T[2])
	check("A Yes afterwards: all three change back, Contact subscribed, counts match", r == counted(1, 1, 1) and all(carries(*d, 1, T[2]) for d in docs), str(r))

	after = {d: whole_row(*d) for d in docs}
	r = choose(P, 0, T[1])
	check("A an older No after the newer Yes: nothing changes, 3 stale", r == counted(stale=3) and {d: whole_row(*d) for d in docs} == after, str(r))
	r = choose(P, 0, T[2])
	check("A the SAME time with the other answer is not older: it is applied", r == counted(1, 1, 1) and all(carries(*d, 0, T[2]) for d in docs), str(r))

	frappe.db.set_value("Contact", made["contact"], AT, T[5])
	frappe.db.commit()
	r = choose(P, 1, T[3])
	check("A one record newer than the call: it is left and counted stale, the others change", r == counted(1, 1, 0, 1) and carries("Contact", made["contact"], 0, T[5]) and carries(*docs[0], 1, T[3]), str(r))
	return made


def later_syncs():
	print("\n== B: upsert_lead and record_claim after a recorded choice ==")
	from chatwootbot_integration.api import upsert_lead

	P = phone(2)
	made = claim(P, "B1", marketing_opt_in=0)
	as_user(SYNC, upsert_lead, P, marketing_opt_in=1)
	check("B control: with no recorded choice upsert_lead still sets the Lead's opt-in", state("CRM Lead", made["lead"])["custom_marketing_opt_in"] == 1)
	choose(P, 0, T[1])
	docs = (("CRM Lead", made["lead"]), ("Trial Order", made["trial_order"]), ("Contact", made["contact"]))
	kept = [state(*d) for d in docs]

	r = as_user(SYNC, upsert_lead, P, marketing_opt_in=1, intent="info", with_contact=True)
	fresh()
	check("B upsert_lead(opt-in 1) after a No: fields stay, the rest of the sync is applied", [state(*d) for d in docs] == kept and r["updated_fields"] == ["custom_latest_intent"], str(r))
	r = claim(P, "B1")
	check("B record_claim replay after a No: fields stay", r["trial_order"] == made["trial_order"] and [state(*d) for d in docs] == kept, str(r["created"]))
	second = claim(P, "B2")
	check("B a new claim after a No: Lead, first Trial Order and Contact keep the No", second["created"]["trial_order"] and second["lead"] == made["lead"] and second["contact"] == made["contact"] and [state(*d) for d in docs] == kept, str(second["created"]))
	new = state("Trial Order", second["trial_order"])
	check("B the NEW Trial Order records what that claim sent, with no choice time", new == {"marketing_opt_in": 1, AT: None}, str(new))

	choose(P, 1, T[2])
	as_user(SYNC, upsert_lead, P, marketing_opt_in=0)
	check("B upsert_lead(opt-in 0) after a recorded Yes leaves the Yes", carries("CRM Lead", made["lead"], 1, T[2]))


def staff_records():
	print("\n== C: a staff-made Customer Contact with no Lead ==")
	P = phone(3)
	customer = staff_customer("Walk In")
	contact = staff_contact("Walk In", P, [("Customer", customer)])
	check("C starts with no Yes (and not unsubscribed)", state("Contact", contact) == {"custom_marketing_opt_in": 0, "unsubscribed": 0, AT: None}, str(state("Contact", contact)))
	r = choose(P, 1, T[1])
	check("C a Yes marks it", r == counted(contacts=1) and carries("Contact", contact, 1, T[1]), str(r))
	r = choose(P, 0, T[2])
	check("C a No unmarks and unsubscribes it", r == counted(contacts=1) and carries("Contact", contact, 0, T[2]), str(r))

	Q = phone(4)
	lead = staff_lead(Q, "Linked")
	other = staff_contact("Other Number", phone(5), [("CRM Lead", lead)])
	r = choose(Q, 0, T[1])
	check("C a No also reaches a Contact linked to the Lead but carrying another number (as erase_subject finds it)", r == counted(1, 0, 1) and carries("Contact", other, 0, T[1]), str(r))


def unknown_number():
	print("\n== D: a number found nowhere ==")
	doctypes = ("CRM Lead", "Trial Order", "Contact", "Contact Phone", "Customer", "Address")
	before = totals(*doctypes)
	for answer in (0, 1):
		r = choose(phone(99), answer, T[1])
		check(f"D opt_in={answer}: success with zero counts", r == counted(), str(r))
	check("D no record created", totals(*doctypes) == before, f"{before}")


def stored_formats():
	print("\n== E: how the number is stored on the record ==")
	from chatwootbot_integration.api import erase_subject

	cases = (
		("98xxx xxxxx (spaces, no +91)", lambda d: f"{d[:5]} {d[5:]}", True),
		("ten digits, no +91", lambda d: d, True),
		("leading 0", lambda d: f"0{d}", True),
		("91 without +", lambda d: f"91{d}", True),
		("+91 with spaces and hyphen", lambda d: f"+91 {d[:5]}-{d[5:]}", True),
		("(+91) in brackets, dots", lambda d: f"(+91) {d[:5]}.{d[5:]}", True),
		("another country code, same last ten digits", lambda d: f"+1{d}", True),
		("nine digits (one missing)", lambda d: d[:9], False),
		("followed by an extension", lambda d: f"{d} ext 2", False),
		("two numbers, this one first", lambda d: f"{d} / 9900000398", False),
		("Devanagari digits", lambda d: d.translate({ord(str(i)): chr(0x966 + i) for i in range(10)}), False),
	)
	for i, (label, spell, found) in enumerate(cases):
		P = phone(20 + i)
		lead, contact = staff_lead(P, f"Fmt{i}"), staff_contact(f"Fmt{i}", P)
		stored = spell(P[-10:])
		# written directly, as old or imported data may be: the insert hooks would normalise it
		frappe.db.set_value("CRM Lead", lead, {"mobile_no": stored, "phone": stored})
		frappe.db.set_value("Contact", contact, {"mobile_no": stored, "phone": stored})
		frappe.db.sql("update `tabContact Phone` set phone = %s where parent = %s", (stored, contact))
		frappe.db.commit()
		plan = as_user("Administrator", erase_subject, P, dry_run=True)
		erasable = {(r["doctype"], r["name"]) for key in ("would_delete", "would_anonymise") for r in plan[key]}
		r = choose(P, 0, T[1])
		want = counted(1, 0, 1) if found else counted()
		agree = (("CRM Lead", lead) in erasable) == found and (("Contact", contact) in erasable) == found
		check(f"E {label}: {'found' if found else 'NOT found'}, and erase_subject agrees", r == want and agree, f"{r} erase finds {len(erasable)}")
		if not found:  # put the number back so that the tidy-up can find the records
			frappe.db.set_value("CRM Lead", lead, {"mobile_no": P, "phone": P})
			frappe.db.set_value("Contact", contact, {"mobile_no": P, "phone": P})
			frappe.db.sql("update `tabContact Phone` set phone = %s where parent = %s", (P, contact))
			frappe.db.commit()

	P = phone(40)
	made = claim(P, "E1")
	stored = f"{P[-10:-5]} {P[-5:]}"
	frappe.db.set_value("Trial Order", made["trial_order"], "mobile_no", stored)
	frappe.db.commit()
	r = choose(P, 0, T[1])
	check("E a Trial Order whose Lead matches is changed whatever its own number looks like", r["trial_orders"] == 1 and carries("Trial Order", made["trial_order"], 0, T[1]), str(r))
	frappe.db.set_value("CRM Lead", made["lead"], {"mobile_no": phone(41), "phone": phone(41)})
	frappe.db.commit()
	r = choose(P, 1, T[2])
	check("E a Trial Order found ONLY by its own number needs the exact E.164 spelling (as erase_subject)", r["trial_orders"] == 0, str(r))
	frappe.db.set_value("Trial Order", made["trial_order"], "mobile_no", P)
	frappe.db.commit()
	r = choose(P, 1, T[2])
	check("E ...and with the exact spelling it is found", r["trial_orders"] == 1, str(r))
	frappe.db.set_value("CRM Lead", made["lead"], {"mobile_no": P, "phone": P})
	frappe.db.commit()


def side_effects():
	print("\n== F: nothing else fires ==")
	from frappe.model.document import Document

	P = phone(6)
	made = claim(P, "F1")
	doctypes = ("Email Queue", "Notification Log", "CRM Notification", "ToDo", "Comment", "Version", "Communication", "Activity Log")
	before = totals(*doctypes)
	events, jobs = [], []
	run_method, enqueue = Document.run_method, frappe.enqueue

	def seen(self, method, *args, **kw):
		events.append((self.doctype, method))
		return run_method(self, method, *args, **kw)

	Document.run_method, frappe.enqueue = seen, lambda *a, **k: jobs.append(a)
	try:
		choose(P, 0, T[1])
		choose(P, 1, T[2])
	finally:
		Document.run_method, frappe.enqueue = run_method, enqueue
	check("F no document hook ran and no job was queued", not events and not jobs, f"{events[:5]} {jobs[:3]}")
	check("F no e-mail, notification, assignment, comment, version or message row added", totals(*doctypes) == before, str(totals(*doctypes)))

	frappe.set_user("Administrator")
	for doctype, name in (("CRM Lead", made["lead"]), ("Contact", made["contact"]), ("Trial Order", made["trial_order"])):
		form = frappe.get_doc(doctype, name)  # a form opened before the answer arrived
		frappe.db.commit()
		choose(P, 0, T[3] if doctype == "CRM Lead" else T[4] if doctype == "Contact" else T[5])
		kind, _ = refused(form.save)
		frappe.db.rollback()
		check(f"F a {doctype} form opened before the change cannot be saved over it", kind == "TimestampMismatchError", str(kind))


def erased_records():
	print("\n== G: records after an erasure request ==")
	from chatwootbot_integration.api import _anonymise_lead, erase_subject

	P = phone(7)
	customer = staff_customer("Buyer")
	contact = staff_contact("Buyer", P, [("Customer", customer)])
	invoice = frappe.get_doc({"doctype": "Sales Invoice", "name": f"ZZ-OPTIN-SI-{TAG}", "customer": customer, "contact_person": contact, "docstatus": 1})
	invoice.db_insert()
	invoices.append(invoice.name)
	frappe.db.set_value("Customer", customer, "disabled", 1)
	frappe.db.commit()
	r = as_user("Administrator", erase_subject, P)
	stamped = frappe.db.get_value("Customer", customer, "custom_erasure_requested_on")
	check("G setup: the held buyer's Contact is kept, unsubscribed, and the Customer stamped", r.get("held") and state("Contact", contact)["unsubscribed"] == 1 and stamped, str(stamped))
	later = frappe.utils.add_to_date(None, seconds=2).strftime("%Y-%m-%d %H:%M:%S")
	r = choose(P, 1, later)
	check("G a kept Contact of a disabled Customer is changed too", r == counted(contacts=1) and carries("Contact", contact, 1, later), str(r))
	fresh()
	check("G custom_erasure_requested_on is left as it is", frappe.db.get_value("Customer", customer, "custom_erasure_requested_on") == stamped)

	Q = phone(8)
	lead = staff_lead(Q, "Anon")
	choose(Q, 1, T[1])
	_anonymise_lead(lead)
	frappe.db.commit()
	check("G an anonymised Lead loses the choice and its time", state("CRM Lead", lead) == {"custom_marketing_opt_in": 0, AT: None}, str(state("CRM Lead", lead)))
	frappe.delete_doc("CRM Lead", lead, force=True, ignore_permissions=True, delete_permanently=True)
	frappe.db.commit()


def yes_needs_the_number():
	print("\n== J: a Yes only for records that carry the number; a No keeps the wider reach ==")
	P = phone(50)
	made = claim(P, "J1")
	lead, direct = made["lead"], made["contact"]
	spaced = claim(P, "J2")["trial_order"]
	elsewhere = claim(P, "J3")["trial_order"]
	frappe.db.set_value("Trial Order", spaced, "mobile_no", f"{P[-10:-5]} {P[-5:]}")
	frappe.db.set_value("Trial Order", elsewhere, "mobile_no", phone(51))
	frappe.db.commit()
	linked = staff_contact("Linked Elsewhere", phone(52), [("CRM Lead", lead)])
	numberless = staff_contact("Linked Numberless", None, [("CRM Lead", lead)])
	second = staff_contact("Second Number", phone(53))
	doc = frappe.get_doc("Contact", second)
	doc.append("phone_nos", {"phone": P})
	doc.save()
	frappe.db.commit()
	holders = [("CRM Lead", lead), ("Trial Order", made["trial_order"]), ("Trial Order", spaced), ("Contact", direct), ("Contact", second)]
	through_link = [("Trial Order", elsewhere), ("Contact", linked), ("Contact", numberless)]

	r = choose(P, 0, T[1])
	check("J No: every record found, linked ones included", r == counted(1, 3, 4) and all(carries(*d, 0, T[1]) for d in holders + through_link), str(r))
	r = choose(P, 1, T[2])
	check("J Yes: the Lead, the Trial Orders holding the number (in any spelling) and the Contacts holding it", r == counted(1, 2, 2) and all(carries(*d, 1, T[2]) for d in holders), str(r))
	check("J Yes: the Trial Order and Contacts reached only through the Lead keep the No and its time", all(carries(*d, 0, T[1]) for d in through_link), str([state(*d) for d in through_link]))
	for d in through_link:
		frappe.db.set_value(*d, AT, T[5])
	frappe.db.commit()
	r = choose(P, 1, T[3])
	check("J Yes: a record it does not apply to is not counted as stale either", r == counted(1, 2, 2), str(r))
	r = choose(P, 0, T[4])
	check("J a later No reaches the linked records again (those holding a newer time are stale)", r == counted(1, 2, 2, 3), str(r))


def erasure_is_a_no():
	print("\n== K: erase_subject records a No on the Contacts it keeps ==")
	from chatwootbot_integration.api import erase_subject

	def stamp(at):
		return at.strftime("%Y-%m-%d %H:%M:%S")

	number = 60
	for kind in ("held", "under review"):
		for reason in ("request", "withdrawn", "expired"):
			P, label = phone(number), f"K {kind}, {reason}"
			customer = staff_customer(f"K{number}")
			contact = staff_contact(f"K{number}", P, [("Customer", customer)])
			if kind == "held":
				invoice = frappe.get_doc({"doctype": "Sales Invoice", "name": f"ZZ-OPTIN-SI-{TAG}-{number}", "customer": customer, "contact_person": contact, "docstatus": 1})
				invoice.db_insert()
				invoices.append(invoice.name)
			else:
				frappe.db.set_value("Customer", customer, "customer_type", "Company")  # a person must look first
			frappe.db.commit()
			number += 1
			choose(P, 1, T[1])
			before = whole_row("Contact", contact)
			as_user("Administrator", erase_subject, P, dry_run=True, reason=reason)
			check(f"{label}: a dry run changes nothing on the Contact", whole_row("Contact", contact) == before)
			start = frappe.utils.now_datetime()
			r = as_user("Administrator", erase_subject, P, reason=reason)
			end = frappe.utils.now_datetime()
			kept = (r.get("held") or []) if kind == "held" else r["retained"]
			check(f"{label}: setup: the Contact is kept", ("Contact", contact) in {(x["doctype"], x["name"]) for x in kept}, str(r)[:300])
			if reason == "expired":
				check(f"{label}: the Contact is untouched: still Yes, same time", whole_row("Contact", contact) == before, str(state("Contact", contact)))
				continue
			now = state("Contact", contact)
			at = frappe.db.get_value("Contact", contact, AT)
			check(f"{label}: No, unsubscribed, dated at the erasure", at and start <= at <= end and now["custom_marketing_opt_in"] == 0 and now["unsubscribed"] == 1, str(now))
			after = whole_row("Contact", contact)
			earlier = choose(P, 1, stamp(frappe.utils.add_to_date(at, minutes=-1)))
			same_second = choose(P, 1, stamp(at))
			check(f"{label}: a Yes given before the erasure, or in its second, arrives stale and changes nothing", earlier == same_second == counted(stale=1) and whole_row("Contact", contact) == after, f"{earlier} {same_second}")
			later = stamp(frappe.utils.add_to_date(at, seconds=2))
			r = choose(P, 1, later)
			check(f"{label}: a Yes given after the erasure applies", r == counted(contacts=1) and carries("Contact", contact, 1, later), str(r))


def kept_for_another_link():
	print("\n== N: a Contact kept for another link ==")
	from chatwootbot_integration.api import erase_subject

	def stamp(at):
		return at.strftime("%Y-%m-%d %H:%M:%S")

	organisation = frappe.get_doc({"doctype": "CRM Organization", "organization_name": f"Zzoptin Org {TAG}"}).insert().name
	fixtures = [("CRM Organization", organisation)]
	for reason in ("request", "withdrawn", "expired"):
		P, label = phone(66 + len(fixtures)), f"N {reason}"
		lead = staff_lead(P, f"Org{reason}")
		holds = staff_contact(f"Holds {reason}", P, [("CRM Organization", organisation)])
		only_linked = staff_contact(f"Linked {reason}", None, [("CRM Organization", organisation), ("CRM Lead", lead)])
		frappe.db.set_value("Contact", only_linked, "custom_marketing_opt_in", 1)  # a Yes it holds, with no time
		frappe.db.commit()
		fixtures += [("Contact", holds), ("Contact", only_linked)]
		choose(P, 1, T[1])  # reaches the Lead and the Contact holding the number
		before = {n: whole_row("Contact", n) for n in (holds, only_linked)}
		start = frappe.utils.now_datetime()
		r = as_user("Administrator", erase_subject, P, reason=reason)
		end = frappe.utils.now_datetime()
		listed = {x["name"]: x["reason"] for x in r["retained"] if x["doctype"] == "Contact"}
		check(f"{label}: setup: both Contacts are kept for the link to the organisation", set(listed) == {holds, only_linked} and all(v.startswith("also linked to CRM Organization") for v in listed.values()), str(listed))
		if reason == "expired":
			check(f"{label}: neither Contact is touched", all(whole_row("Contact", n) == before[n] for n in before), "")
			continue
		now, at = state("Contact", holds), frappe.db.get_value("Contact", holds, AT)
		check(f"{label}: the one holding the number is marked: No, unsubscribed, dated at the erasure", at and start <= at <= end and now["custom_marketing_opt_in"] == 0 and now["unsubscribed"] == 1, str(now))
		check(f"{label}: the one only linked, not holding the number, is left as it is", whole_row("Contact", only_linked) == before[only_linked], str(state("Contact", only_linked)))
		earlier = choose(P, 1, stamp(frappe.utils.add_to_date(at, minutes=-1)))
		check(f"{label}: an earlier Yes for the number arrives stale", earlier == counted(stale=1), str(earlier))
	for doctype, name in reversed(fixtures):  # our own fixtures, by hand
		for attempt in range(6):  # the site's background job that links a new Contact may hold it for a moment
			try:
				frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, delete_permanently=True)
				break
			except frappe.QueryTimeoutError:
				frappe.db.rollback()
				if attempt == 5:
					raise
				time.sleep(3)
		frappe.db.delete("Comment", {"comment_type": "Deleted", "subject": f"{doctype} {name}"})
		frappe.db.commit()  # at once: a later retry's rollback must not undo this one


def lead_kept_for_review():
	print("\n== M: a Lead kept for review takes the No ==")
	from chatwootbot_integration.api import erase_subject

	def stamp(at):
		return at.strftime("%Y-%m-%d %H:%M:%S")

	later_stage = frappe.get_all("CRM Deal Status", filters={"type": "Ongoing"}, order_by="position", pluck="name")[0]
	for number, reason in ((80, "request"), (81, "withdrawn"), (82, "expired")):
		P, label = phone(number), f"M {reason}"
		lead = staff_lead(P, f"Review {reason}")
		deal = sc.deal(lead, later_stage)  # past its first stage: a person must look before anything is erased
		frappe.db.commit()
		check(f"{label}: a Yes is recorded on the Lead", choose(P, 1, T[1]) == counted(leads=1) and carries("CRM Lead", lead, 1, T[1]))
		before = whole_row("CRM Lead", lead)
		as_user("Administrator", erase_subject, P, dry_run=True, reason=reason)
		check(f"{label}: a dry run changes nothing on the Lead", whole_row("CRM Lead", lead) == before)
		start = frappe.utils.now_datetime()
		r = as_user("Administrator", erase_subject, P, reason=reason)
		end = frappe.utils.now_datetime()
		kept = [(x["doctype"], x["name"]) for x in r["retained"] if x["reason"] == "kept until review"]
		check(f"{label}: setup: the Lead is kept until review", ("CRM Lead", lead) in kept and ("CRM Deal", deal) in {(x["doctype"], x["name"]) for x in r["needs_review"]}, str(r)[:300])
		if reason == "expired":
			check(f"{label}: the Lead is unchanged: still Yes, same time", whole_row("CRM Lead", lead) == before, str(state("CRM Lead", lead)))
		else:
			now, at = state("CRM Lead", lead), frappe.db.get_value("CRM Lead", lead, AT)
			check(f"{label}: the Lead says No, dated at the erasure", at and start <= at <= end and now["custom_marketing_opt_in"] == 0, str(now))
			after = whole_row("CRM Lead", lead)
			earlier, same_second = choose(P, 1, T[1]), choose(P, 1, stamp(at))
			check(f"{label}: the earlier Yes, and one given in the erasure's second, arrive stale; the Lead stays 0", earlier == same_second == counted(stale=1) and whole_row("CRM Lead", lead) == after, f"{earlier} {same_second}")
			later = stamp(frappe.utils.add_to_date(at, seconds=2))
			r = choose(P, 1, later)
			check(f"{label}: a Yes given after the erasure applies", r == counted(leads=1) and carries("CRM Lead", lead, 1, later), str(r))
		frappe.db.set_value("CRM Deal", deal, "status", "Qualification")  # the person looked: the next erasure can finish
		frappe.db.commit()
		r = as_user("Administrator", erase_subject, P, reason="request")
		check(f"{label}: tidy-up: the next erasure deletes the Lead and its Deal", not r.get("needs_review") and not frappe.db.exists("CRM Lead", lead) and not frappe.db.exists("CRM Deal", deal), str(r)[:200])


def deleted_customer_feed():
	print("\n== L: erase_subject leaves no 'Deleted' feed comment naming the Customer ==")
	from chatwootbot_integration.api import erase_subject

	def feed(name):
		fresh()
		return {"comment_type": "Deleted", "reference_doctype": "Customer", "subject": f"Customer {name}"}

	P = phone(70)
	customer = staff_customer("Feed")
	other = sc.customer(f"{customer} Other", None)  # a longer name that begins with the erased one
	frappe.db.commit()
	staff_contact("Feed", P, [("Customer", customer)])
	frappe.delete_doc("Customer", other, force=True, ignore_permissions=True, delete_permanently=True)
	frappe.db.commit()
	check("L control: deleting a Customer makes Frappe write the feed comment", frappe.db.count("Comment", feed(other)) == 1)
	r = as_user("Administrator", erase_subject, P)
	deleted = ("Customer", customer) in {(x["doctype"], x["name"]) for x in r["deleted"]}
	n = frappe.db.count("Comment", feed(customer))
	check("L the Customer is deleted and no feed comment names it", deleted and not frappe.db.exists("Customer", customer) and n == 0 and r["purged"].get("Comment"), f"{n} {r['purged']}")
	check("L another Customer's feed comment is left alone", frappe.db.count("Comment", feed(other)) == 1)
	frappe.db.delete("Comment", feed(other))  # of our own deletion by hand
	frappe.db.commit()


def arguments_and_callers(made):
	print("\n== H: arguments ==")
	P = phone(1)
	docs = (("CRM Lead", made["lead"]), ("Contact", made["contact"]))
	before = [whole_row(*d) for d in docs]
	for bad in (2, -1, None, "", "yes", "true", True, False, 1.0, 0.0, "01", [1]):
		kind, text = refused(lambda bad=bad: choose(P, bad, T[5]))
		check(f"H opt_in={bad!r}: INVALID_OPT_IN", kind == "ValidationError" and text.startswith("INVALID_OPT_IN"), f"{kind} {text[:60]}")
	for bad in (None, "", "2026-11-25", "2026-11-25T10:00:00", "2026-11-25 10:00", "2026-11-25 10:00:00+05:30", "2026-02-30 10:00:00", "25-11-2026 10:00:00", 1764000000):
		kind, text = refused(lambda bad=bad: choose(P, 0, bad))
		check(f"H changed_at={bad!r}: INVALID_CHANGED_AT", kind == "ValidationError" and text.startswith("INVALID_CHANGED_AT"), f"{kind} {text[:60]}")
	for bad in (None, "", "9900000301", "+91 99000 00301", 919900000301):
		kind, text = refused(lambda bad=bad: choose(bad, 0, T[5]))
		check(f"H mobile_no={bad!r}: refused as not E.164", kind == "ValidationError" and "E.164" in text, f"{kind} {text[:60]}")
	check("H none of the refused calls changed anything", [whole_row(*d) for d in docs] == before)
	r = choose(P, "0", "2026-11-26 09:00:00")
	check("H the strings '0' and '1' (form-encoded calls) are accepted", r["leads"] == 1 and choose(P, "1", "2026-11-26 09:00:01")["leads"] == 1, str(r))
	kind, _ = refused(lambda: handled(SYNC, "GET", mobile_no=P, opt_in=0, changed_at=T[5]))
	check("H GET is refused (POST only)", kind == "PermissionError", str(kind))

	print("\n== I: who may call it ==")
	check("I the sync user is allowed (all the calls above)", True)
	r = choose(P, 0, "2026-11-26 09:00:02", user="Administrator")
	check("I a System Manager is allowed", r["leads"] == 1, str(r))
	before = [whole_row(*d) for d in docs]
	body = {"mobile_no": P, "opt_in": 1, "changed_at": "2026-11-26 10:00:00"}
	temps = []
	for tag, role in (("crm", "CRM User Custom"), ("clean", "Cleanup Role"), ("sales", "Sales Manager")):
		email = f"zz.optin.{tag}@example.com"
		temps.append(email)
		client = ra.Client(*ra.make_user(email, role))
		c, b = client.call("POST", f"/api/method/{METHOD}", json=body)
		check(f"I REST, another user with {role}: 403", c == 403 and b.get("exc_type") == "PermissionError", f"{c} {b.get('exc_type')}")
		kind, _ = refused(lambda: choose(P, 1, T[5], user=email))
		check(f"I in-process, another user with {role}: PermissionError, before the arguments are looked at", kind == "PermissionError" and refused(lambda: choose("x", 7, "y", user=email))[0] == "PermissionError", str(kind))
	guest = ra.requests.post(f"{ra.BASE}/api/method/{METHOD}", headers={"Host": ra.SITE}, json=body, timeout=60)
	check("I REST without a login: 403", guest.status_code == 403, str(guest.status_code))
	check("I the refused calls changed nothing", [whole_row(*d) for d in docs] == before)
	if os.environ.get("SYNC_KEY"):
		client = ra.Client(os.environ["SYNC_KEY"], os.environ["SYNC_SECRET"])
		c, b = client.call("POST", f"/api/method/{METHOD}", json={**body, "opt_in": 0})
		check("I REST as the real sync user: 200", c == 200 and b.get("message", {}).get("leads") == 1, f"{c} {ra.short(b)}")
	else:
		print("   (SYNC_KEY not set: the real sync user was not called over REST)")
	frappe.set_user("Administrator")
	for email in temps:
		frappe.delete_doc("User", email, force=True, ignore_permissions=True, delete_permanently=True)
	frappe.db.commit()


def remove_user_residue():
	"""What creating and removing the throwaway users wrote."""
	pattern = "%zz.optin.%@example%"
	for contact in frappe.get_all("Contact Email", filters={"email_id": ["like", pattern]}, pluck="parent"):
		frappe.delete_doc("Contact", contact, force=True, ignore_permissions=True, delete_permanently=True)
	frappe.db.commit()
	for doctype, column in (("Permission Log", "for_document"), ("Permission Log", "changes"), ("DefaultValue", "parent"), ("DefaultValue", "defvalue"), ("Version", "docname"), ("Version", "data"), ("Comment", "reference_name"), ("Comment", "comment_email"), ("Comment", "subject"), ("Comment", "content"), ("Deleted Document", "deleted_name"), ("Deleted Document", "data")):  # fmt: skip
		if frappe.db.has_column(doctype, column):
			frappe.db.sql(f"delete from `tab{doctype}` where `{column}` like %s", pattern)
	frappe.db.commit()


def teardown():
	print("\n== tidy-up ==")
	from chatwootbot_integration.api import erase_subject

	for name in invoices:  # a hand-inserted row: removed directly, so the buyer can be erased
		frappe.db.delete("Sales Invoice", {"name": name})
	frappe.db.commit()
	for name in frappe.get_all("Customer", filters={"customer_name": ["like", "%Zzoptin%"]}, pluck="name"):
		frappe.db.set_value("Customer", name, "customer_type", "Individual")  # nothing left to review
	frappe.db.commit()
	for number in numbers:
		try:
			as_user("Administrator", erase_subject, number)
		except Exception as e:
			print("   erase", number[-2:], type(e).__name__, str(e)[:200])
	fresh()
	left = {d: frappe.get_all(d, filters={field: ["like", "%Zzoptin%"]}, pluck="name") for d, field in (("CRM Lead", "first_name"), ("Contact", "first_name"), ("Customer", "customer_name"), ("Address", "address_title"))}  # fmt: skip
	left["Trial Order"] = frappe.get_all("Trial Order", filters={"bot_ref": ["like", f"TR-{TAG}-%"]}, pluck="name")
	check("no test Lead, Contact, Customer, Address or Trial Order left", not any(left.values()), str(left))
	remove_user_residue()
	needles = [n[-10:] for n in numbers] + ["Zzoptin", TAG, "zz.optin."]
	ra.remove_known_leftovers(needles)
	found = ra.sweep(needles)
	check("full-database sweep: nothing of the test subjects left", not found, str(found)[:500])
	ra.remove_test_mails(needles)


def main():
	frappe.init(site=ra.SITE, sites_path=".")
	frappe.connect()
	frappe.set_user("Administrator")
	taken = [f"+9199000003{n:02d}" for n in range(100)]
	if frappe.db.exists("CRM Lead", {"mobile_no": ["in", taken]}) or frappe.db.exists("Contact Phone", {"phone": ["in", taken]}):
		sys.exit("the test numbers are already in use on this site: nothing was done")
	try:
		made = both_answers()
		later_syncs()
		staff_records()
		unknown_number()
		stored_formats()
		side_effects()
		erased_records()
		yes_needs_the_number()
		erasure_is_a_no()
		kept_for_another_link()
		lead_kept_for_review()
		deleted_customer_feed()
		arguments_and_callers(made)
	finally:
		frappe.db.rollback()
		frappe.set_user("Administrator")
		teardown()
	print(f"\n{sum(results)}/{len(results)} checks passed")
	sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
	main()
