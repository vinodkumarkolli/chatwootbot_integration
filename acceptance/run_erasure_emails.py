"""erase_subject and the queued e-mails (`Email Queue`).

Run from the bench `sites` folder (same credentials rules as run_erasure_scenarios.py):

    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_erasure_emails.py development.localhost [base_url]

NOTHING IS SENT: every queued row is addressed to `example.invalid` or held back until 2099, no
sending method is called, and the rows are deleted at the end. `erase_subject` is called over REST as
a throwaway user holding ONLY Cleanup Role.

Older unsent rows already on the site that name a reused record name or a test number are rewritten
too (by design); the script says how many.
"""

import base64
import email
import json
import os
import sys
import time
from email.policy import default

import frappe

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import run_acceptance as ra  # noqa: E402  (Client, make_user, sweep, fresh)
import run_erasure_reasons as rs  # noqa: E402  (fixtures, Eraser)

fresh = ra.fresh
SUBJECT = "Assignment on an erased record"
BODY = "The customer record this message was about has been erased."
UNSENT = ("Not Sent", "Partially Sent", "Sending", "Error")
CLEAN_EMAIL = "zz.mail.clean@example.com"
STAFF = "zz.mail.staff@example.invalid"
FAR = "2099-01-01 00:00:00"
TAMIL = "ஜீமெயில் சோதனை"
results = []
mails = []  # every Email Queue row this script made


def check(label, ok, detail=""):
	ok = bool(ok)
	results.append(ok)
	print(f"[{'PASS' if ok else 'FAIL'}] {label}  {'' if ok else detail}")


def phone(n):
	return f"+9199000002{n:02d}"


def digits(n):
	return phone(n)[-10:]


# ------------------------------------------------------------------ queued mail


def mail(subject, body="Open the record.", status="Not Sent"):
	"""A row built by Frappe itself, never due before 2099."""
	q = frappe.sendmail(recipients=[STAFF], subject=subject, message=body, send_after=FAR)
	mails.append(q.name)
	if status != "Not Sent":
		frappe.db.set_value("Email Queue", q.name, "status", status, update_modified=False)
	return q.name


def assignment(record, person, doctype="CRM Lead", status="Not Sent"):
	"""The shape of Frappe's assignment notice: the person in the subject, the record name in the body."""
	return mail(f"Automation CRM assigned a new task {doctype} {person} to you", f"Assignment for {doctype} {record}", status)


def crafted(message):
	"""A row whose stored message is exactly `message` (headers and body as given)."""
	name = mail("placeholder")
	frappe.db.set_value("Email Queue", name, "message", message.replace("\n", "\r\n"), update_modified=False)
	return name


def raw_message(subject, body, encoding="7bit", subtype="plain"):
	return f'Content-Type: text/{subtype}; charset="utf-8"\nMIME-Version: 1.0\nContent-Transfer-Encoding: {encoding}\nSubject: {subject}\nFrom: staff@example.invalid\nTo: <!--recipient-->\nX-Zz-Header: kept\n\n{body}\n'


def row(name):
	fresh()
	values = frappe.db.sql("select * from `tabEmail Queue` where name = %s", name, as_dict=True)
	recipients = frappe.db.sql("select * from `tabEmail Queue Recipient` where parent = %s order by idx", name, as_dict=True)
	return (dict(values[0]), [dict(r) for r in recipients]) if values else None


def rows(names):
	return {n: row(n) for n in names}


def decoded(raw):
	"""Subject and every part, decoded by the modern e-mail parser (not the code under test)."""
	message = email.message_from_string(raw, policy=default)
	parts = [p.get_content() for p in message.walk() if not p.is_multipart()]
	return "\n".join([str(message["Subject"]), *map(str, parts)])


def other_headers(raw):
	message = email.message_from_string(raw)
	return [(k, v) for k, v in message.items() if k.lower() not in ("subject", "mime-version") and not k.lower().startswith("content-")]


def clean_problems(before, after, needles):
	"""Why this row is not a correctly anonymised version of `before` (empty list: it is)."""
	if not after:
		return ["row is gone"]
	(old, old_to), (new, new_to) = before, after
	problems = []
	same = ("status", "sender", "show_as_cc", "message_id", "send_after", "modified", "retry")
	problems += [f"{f} changed" for f in same if old.get(f) != new.get(f)]
	if [(r["recipient"], r["status"]) for r in old_to] != [(r["recipient"], r["status"]) for r in new_to]:
		problems.append("recipients changed")
	if other_headers(old["message"]) != other_headers(new["message"]):
		problems.append("headers changed")
	message = email.message_from_string(new["message"], policy=default)
	if str(message["Subject"]) != SUBJECT:
		problems.append(f"subject is {message['Subject']!r}")
	if message.is_multipart() or message.get_content().strip() != BODY:
		problems.append("body is not the single fixed text")
	text = decoded(new["message"]) + "\n" + new["message"]
	text += json.dumps([new, new_to], default=str, ensure_ascii=False)
	problems += [f"still holds {n!r}" for n in needles if n.lower() in text.lower()]
	if new["error"] or new["attachments"] or any(r.get("error") for r in new_to):
		problems.append("error or attachments left")
	return problems


def listed(response, key="anonymised"):
	return {r["name"] for r in response.get(key, []) if r == {"doctype": "Email Queue", "name": r["name"]}}


def erase_and_compare(era, label, number, expected, untouched, needles, **kw):
	"""Dry run, real run, second run: which of this script's rows each one lists and changes."""
	frappe.db.commit()
	time.sleep(4)
	mine = [*expected, *untouched]
	before = rows(mine)
	code_d, dry, body = era.call(number, dry_run=True, **kw)
	after_dry = rows(mine)
	planned = listed(dry, "would_anonymise")
	wrong = f"missing={sorted(expected[n] for n in set(expected) - planned)} extra={sorted(untouched[n] for n in set(untouched) & planned)}"
	check(f"{label} dry run: lists exactly the expected rows and changes none", code_d == 200 and planned & set(mails) == set(expected) and after_dry == before, f"{code_d} {wrong} {ra.short(body)}")  # fmt: skip
	code, real, body = era.call(number, **kw)
	after = rows(mine)
	check(f"{label} real run: lists the same rows as the dry run", code == 200 and listed(real) == planned, f"{code} {sorted(listed(real) ^ planned)} {ra.short(body)}")  # fmt: skip
	bad = {why: p for n, why in expected.items() if (p := clean_problems(before[n], after[n], needles))}
	check(f"{label}: {len(expected)} rows anonymised, status/recipients/headers kept, no name, record name or number", not bad and listed(real) & set(mails) == set(expected), str(bad)[:600])  # fmt: skip
	changed = [why for n, why in untouched.items() if after[n] != before[n]]
	check(f"{label}: {len(untouched)} other rows byte for byte unchanged", not changed, str(changed))
	_c, again, body = era.call(number, **kw)
	check(f"{label} second run: finds no row and changes none", _c == 200 and not listed(again) and rows(mine) == after, f"{_c} {[expected.get(n) or untouched.get(n) or n for n in listed(again)]}")  # fmt: skip
	return real


def drop_mails():
	frappe.set_user("Administrator")
	fresh()
	for doctype in ("Email Queue Recipient", "Email Queue"):
		if mails:
			frappe.db.delete(doctype, {"parent" if doctype.endswith("Recipient") else "name": ["in", mails]})
	mails.clear()
	frappe.db.commit()


# ------------------------------------------------------------------ scenarios


def held_buyer(era):
	for i, reason in enumerate(("request", "withdrawn", "expired")):
		print(f"\n== H held buyer, reason={reason} ==")
		P, tag = phone(10 + i), f"Zzmail Buyer{i}"
		ld = rs.lead(P, tag)
		cust = rs.customer(tag, P)  # same name as the person, as for a real buyer
		both = [("CRM Lead", ld), ("Customer", cust)]
		kept_c = rs.contact(tag, P, both)  # its name holds the Lead's record name
		kept_a = rs.address(tag, P, both)
		frappe.db.set_value("Customer", cust, {"customer_primary_contact": kept_c, "customer_primary_address": kept_a})
		order = rs.trial_order(ld, f"TR-ZZMAILH{i}")
		held_deal = rs.deal(ld, erpnext_customer=cust)
		free_deal = rs.deal(ld)
		quote = rs.quotation(f"ZZ-MAIL-Q-H{i}", "CRM Deal", held_deal, 0)
		invoice = rs.sales_invoice(f"ZZ-MAIL-SI-H{i}", cust, contact_person=kept_c, customer_address=kept_a)
		check(f"H {reason} setup: the kept Contact's name contains the Lead's record name", ld in kept_c, kept_c)

		expected = {assignment(ld, tag, status=s): f"Lead, {s}" for s in UNSENT}
		failed = next(n for n, why in expected.items() if why == "Lead, Error")
		frappe.db.set_value("Email Queue", failed, {"error": f"Traceback: could not send to {tag} about {ld} ({digits(10 + i)})", "attachments": json.dumps([{"print_format_attachment": 1, "doctype": "CRM Lead", "name": ld}])}, update_modified=False)  # fmt: skip
		frappe.db.sql("update `tabEmail Queue Recipient` set error = %s where parent = %s", (f"refused: {ld}", failed))
		expected[assignment(order, tag, "Trial Order")] = "Trial Order"
		expected[assignment(held_deal, tag, "CRM Deal")] = "anonymised Deal of the held Customer"
		expected[assignment(free_deal, tag, "CRM Deal")] = "deleted Deal"
		expected[mail("Call back", f"Please call {phone(10 + i)} today.")] = "number only"
		expected[mail("Follow up", f'<a href="http://x.invalid/crm/leads/{ld}#activity">open</a>')] = "record name in a link"

		untouched = {
			assignment(ld, tag, status="Sent"): "Sent",
			mail(f"Assignment on {cust}", f"Assignment for Customer {cust}"): "about the held Customer",
			mail("Call back", f"{cust} can be reached on {digits(10 + i)}"): "number + held Customer",
			mail("Contact", f"Contact {kept_c} phone {digits(10 + i)}"): "number + kept Contact",
			mail("Contact", f"Assignment for Contact {kept_c}"): "kept Contact (name holds the Lead name)",
			mail("Delivery", f"Address {kept_a} phone {digits(10 + i)}"): "number + kept Address",
			mail("Invoice", f"Invoice {invoice} for {digits(10 + i)}"): "number + held Sales Invoice",
			mail("Quote", f"Assignment for Quotation {quote}, call {digits(10 + i)}"): "number + retained Quotation",
			mail("Greeting", f"{tag} was here"): "person's name only",
			mail("Other record", f"Assignment for CRM Lead {ld}0 and {ld}-1"): "record names that only start the same",
		}
		m = erase_and_compare(era, f"H {reason}", P, expected, untouched, [tag, ld, order, held_deal, free_deal, digits(10 + i)], reason=reason)  # fmt: skip
		check(f"H {reason}: the Customer is held", ("Customer", cust) in rs.pairs(m.get("held")), str(m.get("held")))
		drop_mails()


def plain_subject(era):
	for i, reason in enumerate(("request", "withdrawn", "expired")):
		print(f"\n== P Lead, plain Customer, Deal, draft Quotation, reason={reason} ==")
		P, tag = phone(20 + i), f"Zzmail Plain{i}"
		ld = rs.lead(P, tag)
		cust = rs.customer(tag + " Customer", P)
		own_deal = rs.deal(ld, erpnext_customer=cust)
		other_deal = rs.deal(ld)
		quote = rs.quotation(f"ZZ-MAIL-Q-P{i}", "Customer", cust, 0)
		order = rs.trial_order(ld, f"TR-ZZMAILP{i}")
		erased = {assignment(order, tag, "Trial Order"): "Trial Order", assignment(other_deal, tag, "CRM Deal"): "other Deal"}
		theirs = {assignment(own_deal, tag, "CRM Deal"): "the Customer's Deal", assignment(quote, tag, "Quotation"): "the Customer's Quotation"}
		untouched = {mail("Quote", f"Quotation {quote}0 and {quote}-1"): "Quotation names that only start the same"}
		if reason == "expired":  # the Customer is left, with its Deal and Quotation
			untouched.update({n: why + " (left)" for n, why in theirs.items()})
			untouched[mail("Call", f"{cust} {digits(20 + i)}")] = "number + left Customer"
			expected = dict(erased)
		else:
			expected = {**erased, **theirs, mail("Call", f"{cust} {digits(20 + i)}"): "number + erased Customer"}
		if reason == "expired":
			frappe.db.commit()
			_c, plan, _b = era.call(P, dry_run=True, reason=reason)
			stays = ("CRM Lead", ld) in {(r["doctype"], r["name"]) for r in plan.get("retained", [])}
		else:
			stays = False
		(untouched if stays else expected)[assignment(ld, tag)] = "Lead"
		erase_and_compare(era, f"P {reason}", P, expected, untouched, [tag, ld, order, other_deal, digits(20 + i), *([] if reason == "expired" else [own_deal, quote])], reason=reason)  # fmt: skip
		drop_mails()


def kept_until_review(era):
	for i, reason in enumerate(("request", "expired")):
		print(f"\n== K records kept until review, reason={reason} ==")
		P, tag = phone(30 + i), f"Zzmail Review{i}"
		ld = rs.lead(P, tag)
		order = rs.trial_order(ld, f"TR-ZZMAILK{i}")
		if reason == "request":  # a Deal past its first stage
			listed_record = ("CRM Deal", rs.deal(ld, rs.later_status()))
		else:  # a Customer without sales records, reachable only through the Lead
			cust = rs.customer(tag + " Customer")
			rs.contact(tag + " Nophone", None, [("CRM Lead", ld), ("Customer", cust)])
			listed_record = ("Customer", cust)
		expected = {assignment(order, tag, "Trial Order"): "Trial Order", mail("Call", f"ring {digits(30 + i)}"): "number only"}
		untouched = {
			assignment(ld, tag, status="Not Sent"): "Lead kept until review",
			assignment(ld, tag, status="Error"): "Lead kept until review, Error",
			mail("Call", f"{ld} on {digits(30 + i)}"): "number + Lead kept until review",
			mail("Call", f"{listed_record[1]} on {digits(30 + i)}"): "number + listed record",
		}
		m = erase_and_compare(era, f"K {reason}", P, expected, untouched, [tag, order, digits(30 + i)], reason=reason)
		check(f"K {reason}: the Lead is kept until review", {"doctype": "CRM Lead", "name": ld, "reason": "kept until review"} in m.get("retained", []), str(m.get("retained")))  # fmt: skip
		drop_mails()


def same_name(era):
	print("\n== S another person with the same name ==")
	tag = "Zzmail Samename"
	first, second = rs.lead(phone(40), tag), rs.lead(phone(41), tag)
	expected = {assignment(first, tag): "erased Lead"}
	untouched = {assignment(second, tag): "the other person's Lead", mail("Hello", f"{tag} called"): "name only"}
	erase_and_compare(era, "S", phone(40), expected, untouched, [first, digits(40)])
	drop_mails()


def encodings(era):
	print("\n== N non-English names and record names hidden by header or transfer encoding ==")
	P = phone(50)
	ld = rs.lead(P, TAMIL)
	b64 = lambda text: base64.b64encode(text.encode()).decode()  # noqa: E731
	soft = ld[:7] + "=\n" + ld[7:]
	in_subject = raw_message(f"=?utf-8?b?{b64(f'{TAMIL} {ld}')}?=", "Open the record.")
	cases = {
		"Frappe's own encoding of a Tamil name": assignment(ld, TAMIL),
		"record name only in an encoded Tamil subject": crafted(in_subject),
		"record name split by a quoted-printable line break": crafted(raw_message(TAMIL.encode("unicode_escape").decode(), f"Assignment for CRM Lead {soft}", "quoted-printable")),
		"record name in a base64 HTML body": crafted(raw_message("Task", b64(f"<p>{TAMIL}</p><b>{ld}</b>"), "base64", "html")),
		"malformed encoded subject": crafted(raw_message("=?utf-8?b?abcde?=", f"Assignment for CRM Lead {soft}", "quoted-printable")),
		"charset that cannot be decoded leniently": crafted(raw_message("=?idna?q?xn--zz-?=", f"Assignment for CRM Lead {soft}", "quoted-printable").replace('charset="utf-8"', 'charset="idna"')),
		"number split by a quoted-printable line break": crafted(raw_message("Task", f"call +91{digits(50)[:4]}=\n{digits(50)[4:]}", "quoted-printable")),
	}  # fmt: skip
	frappe.db.commit()
	hidden = [why for why, n in cases.items() if why != "Frappe's own encoding of a Tamil name" and (ld in row(n)[0]["message"] or digits(50) in row(n)[0]["message"])]  # fmt: skip
	check("N setup: the crafted rows do not hold the record name or number in the raw column", not hidden, str(hidden))
	erase_and_compare(era, "N", P, {n: why for why, n in cases.items()}, {mail("Hello", TAMIL): "Tamil name only"}, [TAMIL, ld, digits(50)])  # fmt: skip
	drop_mails()


def real_assignment(era):
	print("\n== A the assignment e-mail Frappe itself queues, and what a later send would carry ==")
	from frappe.email.doctype.email_queue.email_queue import SendMailContext

	P, tag = phone(60), "Zzmail Assigned"
	doc = frappe.get_doc({"doctype": "CRM Lead", "first_name": tag, "mobile_no": P, "lead_owner": STAFF, "status": "New"}).insert()
	ld = rs.track("CRM Lead", doc.name)
	found = []
	for _attempt in range(20):
		frappe.db.commit()
		found = [
			n
			for n in frappe.db.sql("select distinct parent from `tabEmail Queue Recipient` where recipient = %s", STAFF, pluck=True)
			if ld in decoded(frappe.db.get_value("Email Queue", n, "message"))
		]
		if found:
			break
		time.sleep(1)
	for n in found:
		mails.append(n)
		frappe.db.set_value("Email Queue", n, "send_after", FAR, update_modified=False)
	check("A giving a Lead to a staff user queued an e-mail naming it, with no reference columns", found and not any(row(n)[0]["reference_name"] for n in found), str(found))
	erase_and_compare(era, "A", P, {n: "assignment notice" for n in found}, {}, [tag, ld, digits(60)])
	for n in found:
		queued = frappe.get_doc("Email Queue", n)
		sent = SendMailContext(queued).build_message(STAFF).decode()  # builds the bytes; sends nothing
		check("A what would be sent is the fixed subject and text, to the same recipient", str(email.message_from_string(sent, policy=default)["Subject"]) == SUBJECT and BODY in decoded(sent) and STAFF in sent and tag not in decoded(sent) and ld not in decoded(sent), decoded(sent)[:300])  # fmt: skip
	drop_mails()


def sent_meanwhile():
	print("\n== L a row sent between the search and the rewrite is left alone ==")
	from chatwootbot_integration.api import _rewrite_email

	n = assignment("CRM-LEAD-0000-00000", "Zzmail Late", status="Sent")
	frappe.db.commit()
	before = row(n)
	done = _rewrite_email(n, lambda text: True, lambda value: True)
	check("L not rewritten, byte for byte unchanged", done is False and row(n) == before, str(done))
	drop_mails()


# ------------------------------------------------------------------ the second pass

LATE_JOB = "chatwootbot_integration.api._anonymise_late_emails"


def wait_until_rewritten(names, seconds=60):
	"""Until the background worker has rewritten all these rows (or the time is up)."""
	for _attempt in range(seconds):
		if all(f"Subject: {SUBJECT}" in row(n)[0]["message"] for n in names):
			return True
		time.sleep(1)
	return False


def late_rows(era):
	print("\n== T rows queued after the erasure are rewritten by the second pass (real worker) ==")
	P, tag = phone(70), "Zzmail Late"
	ld = rs.lead(P, tag)
	order = rs.trial_order(ld, "TR-ZZMAILT")
	frappe.db.commit()
	time.sleep(4)
	code, _plan, body = era.call(P, dry_run=True)
	probe = assignment(ld, tag)
	frappe.db.commit()
	before = row(probe)
	time.sleep(12)
	check("T a dry run queues no second pass", code == 200 and row(probe) == before, ra.short(body))
	drop_mails()

	code, _body = era.client.call("POST", rs.ERASE, json={"mobile_no": P})
	# queued straight after the response, as a late notice job would; the second pass is still waiting
	late = {assignment(ld, tag): "late notice, Lead", assignment(order, tag, "Trial Order", "Error"): "late notice, Trial Order"}
	others = {
		assignment(ld, tag, status="Sent"): "Sent",
		assignment(f"{ld}0", tag): "record name that only starts the same",
		mail("Call back", f"Please call {phone(70)}"): "number only (the second pass is not given the number)",
		mail("Hello", f"{tag} was here"): "name only",
	}
	frappe.db.commit()
	before = rows([*late, *others])
	done = wait_until_rewritten(late)
	after = rows([*late, *others])
	bad = {why: p for n, why in late.items() if (p := clean_problems(before[n], after[n], [tag, ld, order]))}
	check("T late rows naming the erased records are anonymised, status and recipients kept", code == 200 and done and not bad, f"{code} done={done} {bad}")  # fmt: skip
	changed = [why for n, why in others.items() if after[n] != before[n]]
	check(f"T {len(others)} other late rows byte for byte unchanged", not changed, str(changed))
	drop_mails()


def immediate_erase(era):
	print("\n== I erase straight after giving a Lead to a staff user, without waiting for the notice ==")
	leads, erased = {}, []
	for i in range(5):
		P, tag = phone(80 + i), f"Zzmail Quick{i}"
		doc = frappe.get_doc({"doctype": "CRM Lead", "first_name": tag, "mobile_no": P, "lead_owner": STAFF, "status": "New"}).insert()  # fmt: skip
		leads[rs.track("CRM Lead", doc.name)] = tag
		rs.lead(phone(60 + i), f"Zzmail Spacer{i}")  # so the erased Lead's name is not given out again
		frappe.db.commit()
		for _attempt in range(5):
			code, body = era.client.call("POST", rs.ERASE, json={"mobile_no": P})
			if code != 508:  # the site's background Contact linking: retry
				break
			time.sleep(1)
		erased.append((code, doc.name in [d["name"] for d in (body.get("message") or {}).get("deleted", [])]))
	check("I all five Leads erased", all(code == 200 and done for code, done in erased), str(erased))
	check("I five different record names", len(leads) == 5, str(list(leads)))
	began = time.time()
	for _attempt in range(45):  # until the notice jobs and the second passes have run
		time.sleep(1)
		fresh()
		queued = frappe.db.sql("select distinct parent from `tabEmail Queue Recipient` where recipient = %s", STAFF, pluck=True)
		texts = [decoded(row(n)[0]["message"]) for n in queued]
		naming = [name for name, tag in leads.items() if any(name in t or tag in t for t in texts)]
		if len(queued) >= 5 and not naming:
			break
	mails.extend(queued)
	waited = round(time.time() - began, 1)
	check("I a notice was queued for each Lead, and none still names a Lead or person", len(queued) >= 5 and not naming, f"queued={len(queued)} naming={naming}")  # fmt: skip
	print(f"[INFO] I all notices clean {waited}s after the last erasure")
	drop_mails()


def reused_names_and_window():
	print("\n== U the second pass and a record name that has been given out again ==")
	from chatwootbot_integration.api import _anonymise_late_emails

	started = str(frappe.utils.now_datetime())
	# the erased record's name, before a new record takes it: rows are made around the new Lead
	doc = frappe.new_doc("CRM Lead")
	doc.update({"first_name": "Zzmail Newholder", "mobile_no": phone(90), "lead_owner": "Administrator", "status": "New"})
	doc.insert()
	holder = rs.track("CRM Lead", doc.name)
	created = frappe.db.get_value("CRM Lead", holder, "creation")
	older = assignment(holder, "Zzmail Old")
	newer = assignment(holder, "Zzmail Newholder")
	stale = assignment(holder, "Zzmail Old")
	for name, when in ((older, frappe.utils.add_to_date(created, seconds=-0.001)), (newer, frappe.utils.add_to_date(created, seconds=1)), (stale, frappe.utils.add_to_date(started, minutes=-20))):  # fmt: skip
		frappe.db.set_value("Email Queue", name, "creation", when, update_modified=False)
	frappe.db.commit()
	before = rows([older, newer, stale])
	found = _anonymise_late_emails([("CRM Lead", holder)], started, started, wait=0)
	frappe.db.commit()
	after = rows([older, newer, stale])
	check("U a row queued before the new record took the name is rewritten", found == [older] and not clean_problems(before[older], after[older], [holder, "Zzmail Old"]), str(found))  # fmt: skip
	check("U a row about the new holder of the name is unchanged", after[newer] == before[newer], "")
	check("U a row from well before the erasure is unchanged", after[stale] == before[stale], "")
	# an anonymised record still exists and is older than the erasure: it is not a new holder
	later = str(frappe.utils.add_to_date(created, seconds=60))
	found = _anonymise_late_emails([("CRM Lead", holder)], later, later, wait=0)
	frappe.db.commit()
	check("U a record that existed before the erasure (anonymised) does not shield its rows", newer in found, str(found))
	took = []
	for ago in (0, 60):
		finished = str(frappe.utils.add_to_date(frappe.utils.now_datetime(), seconds=-ago))
		began = time.time()
		_anonymise_late_emails([("CRM Lead", holder)], finished, finished, wait=3)
		took.append(round(time.time() - began, 1))
	check("U the job waits after a fresh erasure, and not again when it has queued behind others", took[0] >= 2.5 and took[1] < 2.5, str(took))
	drop_mails()


def job_arguments():
	print("\n== J what goes into the job queue (in-process, rolled back) ==")
	from chatwootbot_integration.api import erase_subject

	P, tag = phone(95), "Zzmail Jobargs"
	ld = rs.lead(P, tag)
	order = rs.trial_order(ld, "TR-ZZMAILJ")
	frappe.db.commit()
	time.sleep(4)
	fresh()
	enqueue, calls = frappe.enqueue, []

	def capture(method, *args, **kwargs):
		if method == LATE_JOB:
			return calls.append(kwargs)
		return enqueue(method, *args, **kwargs)

	frappe.enqueue = capture
	try:
		frappe.set_user(CLEAN_EMAIL)
		erase_subject(mobile_no=P, dry_run=True)
		dry = len(calls)
		erase_subject(mobile_no=P)
		erase_subject(mobile_no=phone(96))  # nothing known about this number
	finally:
		frappe.enqueue = enqueue
		frappe.db.rollback()
		frappe.set_user("Administrator")
	check("J one job for a real erasure, after commit; none for a dry run or when nothing is erased", dry == 0 and len(calls) == 1 and calls[0]["enqueue_after_commit"] is True, f"dry={dry} {calls}")  # fmt: skip
	sent = {k: v for k, v in (calls[0] if calls else {}).items() if k not in ("queue", "enqueue_after_commit")}
	text = json.dumps(sent)
	check("J the job is given record names and the two times only", set(sent) == {"records", "started", "finished"} and sorted(map(tuple, sent["records"])) == [("CRM Lead", ld), ("Trial Order", order)] and not any(x in text for x in (tag, digits(95), "Zzmail")), text)  # fmt: skip


# ------------------------------------------------------------------ main


def teardown():
	"""Remove the fixtures, the queued rows, then the audit rows that removing them by hand wrote."""
	frappe.set_user("Administrator")
	fresh()
	mails.extend(frappe.db.sql("select distinct parent from `tabEmail Queue Recipient` where recipient = %s", STAFF, pluck=True))
	drop_mails()
	for doctype, name in reversed(rs.made):
		if doctype == "Quotation":
			frappe.db.delete("Quotation Item", {"parent": name})
		if doctype in ("Quotation", "Sales Invoice"):
			frappe.db.delete(doctype, {"name": name})
		elif frappe.db.exists(doctype, name):
			frappe.delete_doc(doctype, name, force=True, ignore_permissions=True, delete_permanently=True)
	for user in (CLEAN_EMAIL, STAFF):
		for contact in frappe.get_all("Contact Email", filters={"email_id": user}, pluck="parent"):
			frappe.delete_doc("Contact", contact, force=True, ignore_permissions=True, delete_permanently=True)
		frappe.delete_doc("User", user, force=True, ignore_permissions=True, delete_permanently=True)
	frappe.db.commit()
	time.sleep(5)
	fresh()
	columns = (("Version", "data"), ("Comment", "subject"), ("Comment", "content"), ("Deleted Document", "data"), ("Activity Log", "subject"), ("Notification Log", "subject"), ("Error Log", "method"), ("Series", "name"))  # fmt: skip
	for table, column in columns:
		for needle in ("%Zzmail%", "%ZZ-MAIL%", "%99000002%", f"%{TAMIL}%", "%zz.mail.%@example%"):
			if frappe.db.has_column(table, column):
				frappe.db.sql(f"delete from `tab{table}` where `{column}` like %s", needle)
	# the rest of what creating and removing the two throwaway users wrote
	for doctype, column in (("Permission Log", "for_document"), ("Permission Log", "changes"), ("DefaultValue", "parent"), ("DefaultValue", "defvalue"), ("Version", "docname"), ("Comment", "reference_name"), ("Comment", "comment_email"), ("Deleted Document", "deleted_name")):  # fmt: skip
		if frappe.db.has_column(doctype, column):
			frappe.db.sql(f"delete from `tab{doctype}` where `{column}` like %s", "%zz.mail.%@example%")
	frappe.db.commit()


def main():
	frappe.init(site=ra.SITE, sites_path=".")
	frappe.connect()
	frappe.set_user("Administrator")
	started = frappe.utils.now_datetime()
	era = rs.Eraser(ra.Client(*ra.make_user(CLEAN_EMAIL, "Cleanup Role")))
	ra.make_user(STAFF, "Sales User")
	try:
		held_buyer(era)
		plain_subject(era)
		kept_until_review(era)
		same_name(era)
		encodings(era)
		real_assignment(era)
		sent_meanwhile()
		late_rows(era)
		immediate_erase(era)
		reused_names_and_window()
		job_arguments()
	finally:
		teardown()
	needles = ["99000002", "Zzmail", "ZZ-MAIL", "TR-ZZMAIL", TAMIL, "zz.mail."]
	ra.remove_known_leftovers(needles)
	left = ra.sweep(needles)
	check("full-database sweep: nothing of the test subjects left", not left, str(left)[:600])
	ra.remove_test_mails(needles)
	older = frappe.db.sql(
		"select count(*) from `tabEmail Queue` where creation < %s and message like %s", (started, f"%Subject: {SUBJECT}%")
	)[0][0]
	print(f"[INFO] unsent rows older than this run that now carry the erased-record subject: {older}")
	print(f"\n{sum(results)}/{len(results)} checks passed")
	sys.exit(0 if all(results) else 1)


if __name__ == "__main__":
	main()
