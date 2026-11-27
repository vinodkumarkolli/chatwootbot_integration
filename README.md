# chatwootbot_integration

ERPNext / Frappe CRM side of the Swarna WhatsApp chatbot (Chatwoot) integration.
A Windmill workflow writes to it over REST; this app has no Windmill or bot code.

## Install (dev or production bench that already has erpnext, crm, core_customizations)

    bench get-app <repo-url> --branch <branch>      # or: pip install -e apps/chatwootbot_integration
    bench --site <site> install-app chatwootbot_integration
    bench restart                                   # a running server must re-read the app list

Creates: `Trial Order`, `Trial Order Item`, `Conversation Intent` (+ 8 intents), `custom_*` fields on CRM Lead
(Chatbot tab), role `Cleanup Role`, user `automation.cleanup@sravie.in` (no API key), the Campaign
`SUJITHA10` (only if absent), and Cleanup Role permissions. All idempotent (also run as a patch).

API keys: generate them yourself in User > automation.cleanup@sravie.in > API Access > Generate Keys.

## Uninstall

    bench --site <site> uninstall-app chatwootbot_integration

Removes the doctypes and tables, the CRM Lead custom fields **and their columns**, the Cleanup Role permission
rows (restoring stock permissions for doctypes we copied), the role and the user. The Campaign is left in place.

## Acceptance tests (REST)

    cd sites && ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_acceptance.py <site> [base_url]

Uses throwaway mirror users, or the real keys if SYNC_KEY/SYNC_SECRET/CLEANUP_KEY/CLEANUP_SECRET/LEAD_OWNER are set.

## Role swap for automation.crm@sravie.in (NOT done by the app; do it deliberately)

`CRM User Custom` is created and permissioned by the install but assigned to nobody. `Trial Order`
grants read/write/create to `CRM User Custom` and read/write to `Sales Manager`; it grants nothing to
`Sales User`. A site that was installed before that change keeps its old `Sales User` row until the
doctype is reloaded by `bench migrate`, so the ORDER below matters: until step 1 is done the live
user still needs that row, and after step 2 it must be gone.

1. SWAP the role (dev first):

       bench --site <site> console
       >>> u = frappe.get_doc("User", "automation.crm@sravie.in")
       >>> u.add_roles("CRM User Custom"); u.remove_roles("Sales User"); frappe.db.commit()

2. Then apply the Trial Order permissions: `bench --site <site> migrate`
   (or `bench --site <site> reload-doc chatwootbot_integration doctype trial_order`).
3. VERIFY the `Sales User` row is gone and the new ones are present:

       >>> frappe.db.sql("select role,`read`,`write`,`create`,`delete` from tabDocPerm where parent='Trial Order'")

   Expected roles: CRM User Custom (r/w/c), Sales Manager (r/w), Cleanup Role (r/d), System Manager (full) -
   no `Sales User`. Also make sure there is no `Custom DocPerm` row for Trial Order.
4. Smoke-test: Windmill `upsert_lead` + Trial Order create, a Sarvam test call, and
   `acceptance/run_acceptance.py` (SYNC_ROLE unset only if you still want the Sales User comparison).

API keys are unaffected by a role change.

Rollback: `u.add_roles("Sales User"); u.remove_roles("CRM User Custom")`, and restore the Sales User row
in trial_order.json (git revert of the permissions commit) before `bench migrate`.
Re-add `Sales User` BEFORE uninstalling the app (uninstall deletes the role and its assignments).

## upsert_lead and record_claim (for Windmill)

`chatwootbot_integration.api.upsert_lead(mobile_no, first_name, last_name, lead_owner, status, campaign, intent,
conversation_id, consent_at, policy_version, chatwoot_contact_id, marketing_opt_in, whatsapp_verified, with_contact=False)`
finds the CRM Lead for an E.164 number (last 10 digits, any spelling; the Sarvam gate user also finds Leads owned by
others - nobody else does) or creates it. `with_contact=True` also finds-or-creates the Contact for the same number and
links it, atomically. Returns `{name, created, updated_fields}` (+ `contact`, `contact_created`).
Windmill must update Leads through this method: a plain REST PUT is refused for a Lead owned by someone else.

`chatwootbot_integration.api.record_claim(bot_ref, mobile_no, first_name, lead_owner, status, campaign, intent,
consent_at, address, items, last_name, first_intent, chatwoot_contact_id, chatwoot_conversation_id, whatsapp_verified,
marketing_opt_in, policy_version, terms_message_id, claim_message_id)` (role `CRM User Custom`) records a whole claim in
ONE transaction: upsert Lead and Contact, find-or-create the Address linked to the Lead (match on pincode + house_no +
street; stored as address_line1 = house_no[, building_name], address_line2 = street[, landmark]), create the Trial
Order idempotently by `bot_ref`, keep `custom_trial_order_count`. Returns
`{lead, contact, address, trial_order, created: {lead, contact, address, trial_order}}`.

- `items` is optional. When omitted or empty it is built from the Campaign named in `campaign`:
  `[{"item": Campaign.custom_trial_item, "qty": 1}]` (an explicit `items` always wins). The Campaign is read with
  `frappe.db.get_value`, so the calling identity needs no read access to Campaign. Errors, all HTTP 417
  `ValidationError`, message starts with the code and never contains a phone number:
  `CAMPAIGN_NOT_FOUND: <campaign>`, `CAMPAIGN_NO_TRIAL: <campaign>` (free trial off, or no Item),
  `TRIAL_ITEM_DISABLED: <item>` (the Item was disabled after the Campaign was saved). A replay of a `bot_ref`
  never re-reads the Campaign.
- Replaying a `bot_ref` returns the existing documents, creates and changes nothing (the same `bot_ref` for another number
  is refused: 409 `DUPLICATE_BOT_REF`).
- Any failure, even after the Lead was written, rolls back everything this call created.
- Errors: 422 `CallerBlockedError` (`CALLER_BLOCKED: reason=...`) for a blocked/foreign number; 417 validation errors
  (pincode `^[1-9][0-9]{5}$`, items, consent_at, unknown campaign/item/intent); 403 for a caller without the role, or a
  non-gate caller meeting a Lead owned by someone else.
- India Compliance requires a state on an Indian Address. It is `address.state` if sent, otherwise derived from the pincode
  with India Compliance's own pincode table when the first three digits belong to exactly one state; if not (e.g.
  Punjab/Chandigarh), the call fails with a clear message and creates nothing: send `address.state`.

## Campaign: free trial and trial Item

Custom fields on Campaign (created on install, and by patch `add_campaign_free_trial_fields` on existing sites):
`custom_free_trial` (Check, default 0) and `custom_trial_item` (Link to Item; shown and mandatory only when
Free Trial is set; the link filter `disabled = 0, is_sales_item = 1` is a UI hint). `Campaign.validate`
(`campaign_events.validate_free_trial`) enforces it server-side: Free Trial set requires an existing, enabled Item;
Free Trial unset clears the Item. People create Campaigns; the sync identity only reads them (and `record_claim`
reads them for it).

## erase_subject

`chatwootbot_integration.api.erase_subject(mobile_no, bot_refs=[], dry_run=False, confirm_quotations=False,
reason="request")` (Cleanup Role only). One transaction, safe to re-run. There is no scheduled purge in this app.

`reason` is `request`, `withdrawn` or `expired`; anything else (including `null`) is HTTP 417 `ValidationError`,
`INVALID_REASON: reason must be one of request, withdrawn, expired`. Every successful response, dry run included,
echoes the applied value as `reason`. Frappe silently drops arguments a method does not declare, so a caller that
sends `reason` and gets no echo is talking to an older version.

"Subject" means only what is found for this number: its Leads, Contacts, Addresses, Customers (by mobile or a found
Contact), the Deals of those Leads and of Customers without sales records, and their Quotations. A **held** Customer
is one with ANY of Sales Order, Sales Invoice, Delivery Note, POS Invoice (any docstatus), Payment Entry, Journal
Entry (party) or GL Entry.

| Record | `request`, `withdrawn` | `expired` |
|---|---|---|
| Sales documents | unchanged | unchanged |
| Held Customer, with the subject's Contacts/Addresses used on its sales documents or its primary Contact/Address | every field kept, stays enabled; Contact `unsubscribed = 1`; `custom_erasure_requested_on` stamped if empty | unchanged |
| Customer without sales records | erased: deleted, or anonymised if referenced (after review) | left, with its Contacts, Addresses, Deals and Quotations; listed in `needs_review` ("retention expiry: customer without sales records") |
| Subject Deal of a held Customer (`erpnext_customer` or `crm_deal`) | anonymised, never reviewed; its Tasks and Notes deleted | same |
| Other Deals; Quotations when there is no held Customer | erased when safe, else reviewed | same, except those of a Customer without sales records |
| Quotations when there is a held Customer | kept, listed in `retained` | same |
| Another subject Deal that a kept Quotation keeps from being deleted (held Customer) | anonymised like the held Customer's Deals, once erasing Deals is safe | same |
| CRM Lead | deleted, or anonymised if still referenced (kept while a review needs it) | same |
| Trial Orders; the subject's other Contacts/Addresses; related messages | deleted (a Contact/Address also linked elsewhere is retained) | same |

The only changes to a kept record besides those in the table are removing its link to an erased Lead.

**Anonymised Deal** - cleared: email, mobile_no, phone, first_name, last_name, lead_name, salutation, gender,
job_title, contact, next_step, lost_notes, and the person's details in each contact row whose Contact does not
survive. Its Tasks and Notes are deleted. Organisation, status, amounts, `lost_reason` and `Customer.crm_deal`
stay. On a Lost Deal whose `lost_reason` is "Other", `lost_notes` is set to "Erased" (the CRM refuses to save such
a Deal without notes). `erpnext_customer` is cleared when that Customer is erased in the same run, and kept
otherwise.

**Messages and history** - rows about erased records (Deleted Document, Version, Comment, Activity Log, File,
Communication, Integration Request, ToDo, notifications) are deleted, and rows mentioning the number are matched as
text. Rows about records kept until review, or left by retention expiry, are not matched. **When any Customer is held, text matching also spares
every row pointing to a document that still exists** and was not erased or anonymised in this call (for example an
Issue of that Customer).

**Queued e-mails** (`Email Queue`) - the assignment notice to a staff user names the record and the person and has
no reference columns. It applies to every `reason`:

| Status | Action |
|---|---|
| Sent | unchanged, kept as a log (until the site's Log Settings clear it) |
| Not Sent, Partially Sent, Sending, Error | anonymised if it matches |

A row matches when its decoded text (subject and every part) holds, as a whole name, the document name of a CRM Lead,
CRM Deal, Trial Order or Quotation erased or anonymised in this run; or when it holds the last 10 digits of the number
(unbroken) and names no record of the subject that is kept (held Customer and what its sales records use, records kept
until review or left by expiry). People's names and Contact/Address names are never matched. An anonymised row keeps
its status, sender, recipients and message headers; the subject becomes "Assignment on an erased record", the body (a
single part) "The customer record this message was about has been erased.", and `attachments` and `error` are cleared,
with any other column holding the same text. **It is still sent.** A send already in progress may go out with the old
text. Each row is listed as `{"doctype": "Email Queue", "name": ...}` in `anonymised` (`would_anonymise`). Every
unsent row is read and decoded on every call, so a long queue makes the call slower. Record names are reused, so an
older unsent row about an erased holder of the same name may be rewritten too.

**Second pass.** A background job makes the assignment notice, so one for a record made or assigned seconds before the
erasure can be queued after the call has read the queue. A real run that erased or anonymised a CRM Lead, CRM Deal,
Trial Order or Quotation therefore queues `_anonymise_late_emails` on the `default` queue, after its commit, behind
the notice jobs already waiting. Starting no sooner than 5 seconds after the erasure, the job rewrites the unsent
rows, queued since 10 minutes before the erasure, that name one of those records. It is given record names only, so it
does not match the number. If a new record has taken one of those names, rows queued from then on are left alone. Its
rows are not in the call's response. It needs a running background worker.

**needs_review** `[{doctype, name, reason}]` - safe erasure of Deals, Quotations and Customers without sales records
needs every Quotation draft or cancelled, every Deal at its initial status (Qualification) and Customer Type not
Company. Otherwise none of them is touched. `confirm_quotations=True` clears ONLY the "submitted Quotation" reason
(they are cancelled, then deleted). Under `expired` each Customer without sales records is listed.
While anything is listed, any Lead or Contact that is the only way to find a listed or held-back record is kept
unchanged and reported in `retained` as "kept until review", so a repeat call with the same arguments lists the
same records. A repeat call is therefore not proof of erasure until `needs_review` is empty.

**dry_run=True** changes nothing and returns `{reason, would_delete, would_anonymise, would_cancel, held,
needs_review, retained, would_purge}`. It runs the same code path as a real run, so the plan cannot drift.
(`would_purge` counts rows existing now; a real run also purges the rows its own deletions write.)

**Known gaps** - not purged by `erase_subject`:

- a late notice that is sent before the second pass reaches it; whose job is still running more than 5 seconds after
  the erasure (possible only with several workers); or that is queued after a new record has taken the erased name;
- a late in-app notification about a record that was anonymised rather than deleted (the second pass handles e-mails
  only; for a deleted record Frappe's own clean-up job removes it);
- search-index rows (`__global_search`): the index is written from a queue, so a record created shortly before erasure
  can appear in it afterwards;
- queued e-mails that name only the person (or a Contact/Address), or that name a record only in their reference
  columns;
- the `Notification Log` Frappe writes when an e-mail fails for good ("Failed to send email with subject: ..."), which
  repeats the original subject, and so the name.

## Tests

    cd sites
    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_acceptance.py <site>            # REST, SYNC_ROLE="CRM User Custom" for the post-swap world
    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_erasure_scenarios.py <site>     # erasure scenarios, dry_run, hold catch-all
    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_erasure_reasons.py <site>       # reason, held Customers, Deal anonymising, repeatable review
    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_erasure_emails.py <site>        # queued e-mails; nothing is sent
    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_real_user_inprocess.py <site>   # gate-user bypass as the real automation.crm
    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_record_claim.py <site>          # record_claim and upsert_lead(with_contact)
    ../env/bin/python ../apps/chatwootbot_integration/acceptance/run_trial_item.py <site>            # Campaign trial item, validation, error codes

Do not uninstall/reinstall the app on a site whose `automation.cleanup@sravie.in` already has API keys: uninstall
deletes that user (and its keys).
