#!/usr/bin/env python3
"""Deterministic synthetic mailbox and labelled queries for the head-to-head benchmark.

Nothing here is real mail. Two accounts, ten folders, a few thousand templated
messages (English and Spanish, threads, PDF/DOCX/XLSX attachments) plus
hand-written "needle" messages that the labelled queries look for.

Query categories and the expected-answer rule were fixed before either system
was run; see CATEGORIES and relevant(). Expected answers are computed from the
corpus by brute force, never from what a search system returned.
"""

from __future__ import annotations

import argparse
import datetime as dt
import functools
import hashlib
import io
import json
import random
import re
import unicodedata
import zipfile
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

CORPUS_VERSION = 1
SEED = 20261216
K = 10
MID_DOMAIN = "h2h.example.test"
ACCOUNTS = {"work": "mail.meridian.example.test", "home": "mail.okafor.example.test"}
OWNER = {"work": ("Dana Okafor", "dana.okafor@meridian.example.test"),
         "home": ("Dana Okafor", "dana@okafor.example.test")}
BACKGROUND = {  # messages generated from templates, per account and folder
    "work": {"Inbox": 880, "Sent": 300, "Archives": 520, "Projects": 260, "Finance": 160},
    "home": {"Inbox": 480, "Sent": 100, "Archives": 160, "Travel": 70, "Receipts": 70},
}

CATEGORIES = {
    "header": "Exact header lookups: sender, recipient, subject words, date range, Message-ID.",
    "phrase": "An exact phrase from the body, typed in quotes.",
    "keywords": "Two to four keywords; every word must occur in the subject or body.",
    "state": "Unread, flagged or folder-scoped lookups combined with a sender, subject or keyword.",
    "attachment_name": "A full or partial attachment file name.",
    "attachment_text": "Words that occur only inside a PDF, DOCX or XLSX attachment.",
    "paraphrase": "A description of one message in wording the message does not use.",
    "typo": "A keyword query with one misspelt word (one letter dropped, swapped or replaced).",
    "negative": "Queries for which no message is relevant; any result is a false positive.",
}

EXPECTED_ANSWER_RULE = """\
A message is relevant to a case only if it satisfies every condition the case states:
sender / recipient: the text is a case-insensitive substring of the From / To header;
subject: every word occurs in the Subject; dates: the Date header falls in the inclusive
day range (UTC); Message-ID: exact match; folder: the message is stored in that folder of
that account; unread / flagged: Thunderbird's read and starred state; attachment name:
case-insensitive substring of an attachment file name; keywords: every query word occurs
as a whole word in the subject or the unquoted body (case and accents ignored); phrase:
the words occur consecutively in the unquoted body; attachment text: every query word
occurs in the text of one attachment; typo: the keyword rule applied to the correctly
spelt query; paraphrase: only the message(s) the query was written to describe. Negative
cases have no relevant message. Each positive case has between 1 and 10 relevant messages."""

# ---------------------------------------------------------------- people

COLLEAGUES = [
    ("Priya Raman", "priya.raman"), ("Tomás Herrera", "tomas.herrera"), ("Ingrid Solberg", "ingrid.solberg"),
    ("Marcus Bell", "marcus.bell"), ("Yuki Tanaka", "yuki.tanaka"), ("Lucía Ferrer", "lucia.ferrer"),
    ("Owen Gallagher", "owen.gallagher"), ("Nadia Haddad", "nadia.haddad"), ("Felix Brandt", "felix.brandt"),
    ("Carmen Ortiz", "carmen.ortiz"), ("Samuel Osei", "samuel.osei"), ("Helena Novak", "helena.novak"),
    ("Raj Patel", "raj.patel"), ("Elena Vidal", "elena.vidal"), ("Jorge Molina", "jorge.molina"),
    ("Beatrice Lang", "beatrice.lang"),
]
COLLEAGUES = [(name, f"{local}@meridian.example.test") for name, local in COLLEAGUES]
SPANISH_COLLEAGUES = [p for p in COLLEAGUES if p[0].split()[0] in {"Tomás", "Lucía", "Carmen", "Elena", "Jorge"}]
EXTERNALS = [
    ("Lena Fischer", "lena.fischer@altamira-systems.example.test"), ("Andrew Cole", "acole@brightwater.example.test"),
    ("Marta Soler", "msoler@iberdata.example.test"), ("Kofi Mensah", "kofi@harbourline.example.test"),
    ("Chloé Bernard", "chloe.bernard@atelier-nord.example.test"), ("Pedro Alves", "palves@lusotech.example.test"),
]
WORK_ROBOTS = [
    ("CI Watch", "noreply@ciwatch.example.test"), ("Dev Weekly", "digest@devweekly.example.test"),
    ("Status Page", "alerts@statuspage.example.test"), ("Meridian Calendar", "calendar@meridian.example.test"),
]
HOME_PEOPLE = [
    ("Adaeze Okafor", "adaeze@okafor.example.test"), ("Chidi Okafor", "chidi@okafor.example.test"),
    ("Maren Kowalski", "maren.kowalski@postbox.example.test"), ("Jonas Weber", "jonas.weber@postbox.example.test"),
    ("Rafael Prieto", "rafael.prieto@fincas-prieto.example.test"), ("Pilar Gómez", "pilar.gomez@postbox.example.test"),
]
HOME_ROBOTS = [
    ("Green Basket", "orders@greenbasket.example.test"), ("RailPass", "no-reply@railpass.example.test"),
    ("City Museum", "newsletter@museum.example.test"), ("Lumen Energía", "facturas@lumen-energia.example.test"),
    ("Northgate Clinic", "appointments@northgate-clinic.example.test"),
]
# Senders that only hand-written messages use, so sender lookups have exact answers.
P = {
    "victor": ("Victor Lindqvist", "victor@northwind-logistics.example.test"),
    "amara": ("Amara Nwosu", "amara.nwosu@castellan-legal.example.test"),
    "paolo": ("Paolo Ricci", "p.ricci@fornace-design.example.test"),
    "greta": ("Greta Holm", "greta.holm@tidewater-insurance.example.test"),
    "hiro": ("Hiro Matsuda", "hmatsuda@kumo-cloud.example.test"),
    "kumo": ("Kumo Cloud Billing", "billing@kumo-cloud.example.test"),
    "isabel": ("Isabel Roca", "iroca@gestoria-roca.example.test"),
    "dmitri": ("Dmitri Volkov", "dvolkov@baltic-freight.example.test"),
    "sofia": ("Sofia Marin", "sofia@marin-arquitectura.example.test"),
    "hr": ("Meridian HR", "hr-notices@meridian.example.test"),
    "facilities": ("Facilities", "facilities@meridian.example.test"),
    "payroll": ("Meridian Payroll", "payroll@meridian.example.test"),
    "security": ("Mail Security", "quarantine@meridian.example.test"),
    "school": ("Northgate Primary", "office@northgate-primary.example.test"),
    "physio": ("Clínica Arco", "citas@clinica-arco.example.test"),
    "bank": ("Banco Litoral", "avisos@banco-litoral.example.test"),
    "work": OWNER["work"], "home": OWNER["home"],
}
P.update({addr.split("@")[0].split(".")[0]: (name, addr) for name, addr in COLLEAGUES + HOME_PEOPLE + EXTERNALS})

# ---------------------------------------------------------------- templates

PROJECTS = ["Kestrel", "Tamarind", "Bluefin", "Orchard", "Halcyon", "Juniper", "Marlin", "Pinnacle",
            "Quillon", "Saffron", "Thistle", "Umbra"]
SYSTEMS = ["billing gateway", "staging cluster", "data warehouse", "identity service", "build farm",
           "mail relay", "reporting portal"]
CITIES = ["Lisbon", "Oslo", "Kraków", "Valencia", "Rotterdam", "Lyon", "Porto", "Bilbao"]
DAYS = ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday"]
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes"]

TOPICS = {
    "ops": (["{system} maintenance on {day}", "{project} deployment status", "Incident report: {system}",
             "Backup report for the {system}", "On-call rota update", "{project} migration tasks"], [
        "The {system} maintenance window is scheduled for {day} at {hour}:00 UTC.",
        "We rolled back the {project} deployment after the health checks failed.",
        "Backups of the {system} completed without errors last night.",
        "The certificate for the {system} expires next month and needs renewing.",
        "Please review the incident report before the postmortem on {day}.",
        "Disk usage on the {system} is above {num} percent again.",
        "The on-call rota for next week is on the wiki page.",
        "Monitoring flagged elevated latency on the {system} for about {num} minutes.",
        "I have opened a ticket to track the {project} migration tasks.",
        "The patch has been applied to all nodes in the {system}.",
        "Let me know if the {project} release can go out on {day}.",
        "Access requests for the {system} now go through the service desk."]),
    "finance": (["Invoice {inv}", "{project} budget update", "Expense claims reminder", "Purchase order approval",
                 "Quarterly forecast", "Credit note for invoice {inv}"], [
        "Invoice {inv} from the supplier is due at the end of the month.",
        "The {project} budget has {num} percent remaining for this quarter.",
        "Please submit your expense claims before {day}.",
        "The purchase order for the new laptops was approved yesterday.",
        "Finance needs the cost centre for the {project} travel bookings.",
        "Reimbursement for the {city} trip will appear in the next payroll run.",
        "The quarterly forecast was revised after the {project} delay.",
        "We are still waiting for the credit note on invoice {inv}.",
        "The audit sample includes {num} transactions from last year.",
        "Can you confirm the VAT number on the supplier record?"]),
    "hr": (["Leave request approved", "Onboarding session", "Performance review forms", "Training budget",
            "Office closure on {day}", "Payroll schedule"], [
        "Your annual leave request for {day} has been approved.",
        "The onboarding session for new starters is on {day} in room {num}.",
        "Performance review forms are due by the end of the month.",
        "The training budget covers one conference per person this year.",
        "Please complete the mandatory security awareness course.",
        "Payroll will be processed two days early because of the public holiday.",
        "The office will be closed on {day} for building works.",
        "We are hiring a new engineer for the {project} team.",
        "Remember to update your emergency contact details in the HR portal."]),
    "meetings": (["{project} sync", "Steering committee agenda", "Minutes: {project} meeting",
                  "Workshop room booking", "All-hands moved"], [
        "Can we move the {project} sync to {day} at {hour}:00?",
        "The agenda for the steering committee is in the shared folder.",
        "Minutes from yesterday's {project} meeting are below.",
        "I will be ten minutes late to the stand-up tomorrow.",
        "Room {num} is booked for the workshop on {day}.",
        "Please add your topics to the agenda before {day}.",
        "The quarterly all-hands has been moved to {day}.",
        "Action items were assigned to {person} and {person2}.",
        "Let's keep the {project} review to thirty minutes."]),
    "research": (["{project} dataset experiments", "Paper decision", "Grant report deadline",
                  "Benchmark results", "Camera-ready deadline"], [
        "The reviewers asked for an additional experiment on the {project} dataset.",
        "Our paper was accepted with minor revisions.",
        "The grant report is due to the funding agency on {day}.",
        "I uploaded the cleaned dataset to the shared drive.",
        "The benchmark results improved by {num} percent after the fix.",
        "The camera-ready deadline for the workshop is {day}.",
        "Could you proofread the related work section?",
        "The ethics board approved the {project} study protocol."]),
    "clients": (["Revised quote for {project}", "Contract renewal", "Demo for the {city} office",
                 "Licence seats", "Statement of work: {project}"], [
        "The client asked for a revised quote for the {project} rollout.",
        "The contract renewal is pending signature from their legal team.",
        "A demo for the {city} office is planned for {day}.",
        "They want to add {num} more seats to the licence.",
        "The proposal was well received, and they will decide by {day}.",
        "Support escalated a complaint about slow response times.",
        "The statement of work for {project} needs one more revision.",
        "Their procurement team requires three references."]),
    "robots": (["Build {num} passed: {project}", "Build {num} failed: {project}", "Weekly digest",
                "Maintenance completed: {system}", "New sign-in detected", "Password expiry notice"], [
        "Build {num} for {project} finished successfully in {hour} minutes.",
        "Build {num} for {project} failed in the integration stage.",
        "Your weekly digest contains {num} new articles.",
        "Scheduled maintenance for the {system} has been completed.",
        "A new sign-in to your account was detected from {city}.",
        "Your password will expire in {num} days.",
        "This is an automated reminder; please do not reply to this message."]),
    "trabajo": (["Reunión del proyecto {project}", "Acta de la reunión", "Presupuesto de {project}",
                 "Factura {inv} pendiente", "Informe trimestral", "Mantenimiento del servidor"], [
        "La reunión de coordinación del proyecto {project} será el {dia} a las {hour}:00.",
        "Adjunto el acta de la última reunión con los acuerdos alcanzados.",
        "Necesitamos cerrar el presupuesto de {project} antes del {dia}.",
        "La factura {inv} del proveedor sigue pendiente de pago.",
        "El despliegue en el entorno de pruebas terminó sin incidencias.",
        "Por favor, revisa el informe trimestral y envíame tus comentarios.",
        "El cliente de {city} ha pedido una nueva oferta.",
        "Recursos humanos recuerda que las vacaciones deben solicitarse con antelación.",
        "El servidor de correo estará en mantenimiento el {dia} por la noche.",
        "Hemos recibido {num} solicitudes de soporte esta semana.",
        "La formación sobre seguridad es obligatoria para todo el equipo.",
        "Queda pendiente la firma del contrato de renovación."]),
    "personal": (["Dinner on {day}?", "Plumber visit", "School closure", "Rent reminder", "Trip photos",
                  "Weekend plans", "Gym closed"], [
        "Are you coming for dinner on {day}? Let me know so I can plan.",
        "The plumber can come on {day} between {hour}:00 and noon.",
        "The school is closed on {day} for a teacher training day.",
        "The rent for next month is due on the first as usual.",
        "We booked the train tickets to {city} for the long weekend.",
        "Don't forget grandma's birthday on {day}.",
        "The gym is closed for refurbishment until {day}.",
        "Photos from the trip to {city} are in the shared album.",
        "Can you bring the folding chairs when you come over?",
        "The car passed its inspection, so that is one thing less to worry about."]),
    "casa": (["¿Comemos el {dia}?", "Visita del fontanero", "Colegio cerrado", "Recibo de la luz",
              "Fotos del viaje", "Cumpleaños de la abuela"], [
        "¿Vienes a comer el {dia}? Avísame para organizarme.",
        "El fontanero puede venir el {dia} por la mañana.",
        "El recibo de la luz de este mes es de {amount} euros.",
        "Hemos comprado los billetes de tren a {city} para el puente.",
        "El colegio estará cerrado el {dia} por jornada de formación.",
        "No olvides el cumpleaños de la abuela el {dia}.",
        "El alquiler del mes que viene se paga el día uno, como siempre.",
        "Las fotos del viaje a {city} están en el álbum compartido.",
        "La comunidad de propietarios se reúne el {dia} en el portal."]),
    "home_robots": (["Your order has shipped", "Appointment confirmation", "Museum newsletter",
                     "Electricity bill", "Your weekly offers"], [
        "Your order has been dispatched and should arrive by {day}.",
        "Your appointment at the clinic is confirmed for {day} at {hour}:30.",
        "The electricity bill for this period is {amount} euros.",
        "This month the museum opens a new exhibition on maps of {city}.",
        "Fresh vegetables are {num} percent off until {day}.",
        "This is an automated message; replies are not monitored."]),
    "travel": (["Booking confirmation: {city}", "Check-in reminder", "Hotel reservation in {city}",
                "Train reservation to {city}", "Travel insurance", "Car hire in {city}"], [
        "Your booking reference for the flight to {city} is {code}.",
        "Check-in opens twenty-four hours before departure.",
        "The hotel in {city} confirmed a late arrival for {day}.",
        "Your seat reservation on the train to {city} is in coach {num}.",
        "Travel insurance for the trip to {city} has been issued.",
        "The car hire desk closes at {hour}:00, so collect the keys before then.",
        "The guided tour in {city} starts at {hour}:00 from the main square."]),
    "receipts": (["Your receipt {code}", "Payment received", "Subscription renewed", "Order delivered",
                  "Electricity bill"], [
        "Thank you for your purchase; your receipt number is {code}.",
        "The total charged to your card was {amount} euros.",
        "You can return items within thirty days of delivery.",
        "Your subscription has been renewed for another year.",
        "The electricity bill for this period is {amount} euros.",
        "Your parcel was delivered to the collection point on {day}."]),
}
FOLDER_TOPICS = {
    ("work", "Inbox"): ["ops", "finance", "hr", "meetings", "research", "clients", "robots", "robots", "trabajo", "trabajo"],
    ("work", "Sent"): ["ops", "finance", "meetings", "research", "clients", "trabajo"],
    ("work", "Archives"): ["ops", "finance", "hr", "meetings", "research", "clients", "robots", "trabajo"],
    ("work", "Projects"): ["ops", "meetings", "research", "clients", "trabajo"],
    ("work", "Finance"): ["finance", "finance", "trabajo"],
    ("home", "Inbox"): ["personal", "personal", "casa", "casa", "home_robots", "home_robots", "travel", "receipts"],
    ("home", "Sent"): ["personal", "casa"],
    ("home", "Archives"): ["personal", "casa", "home_robots"],
    ("home", "Travel"): ["travel"],
    ("home", "Receipts"): ["receipts"],
}
ATTACHMENT_NAMES = ["minutes-{project}-{n}.pdf", "report-{n}.pdf", "invoice-{n}.pdf", "quote-{project}-{n}.pdf",
                    "budget-{project}-{n}.xlsx", "expenses-{n}.xlsx", "agenda-{n}.docx", "summary-{n}.docx",
                    "notes-{n}.txt", "export-{n}.csv"]

# ---------------------------------------------------------------- model


@dataclass
class Mail:
    key: str
    account: str
    folder: str
    sender: tuple
    to: list
    date: dt.datetime
    subject: str
    body: str
    cc: list = field(default_factory=list)
    read: bool = True
    flagged: bool = False
    attachments: list = field(default_factory=list)  # (file name, text)
    references: list = field(default_factory=list)   # Message-IDs, oldest first
    message_id: str = ""

    def __post_init__(self):
        self.message_id = self.message_id or f"<{self.key}@{MID_DOMAIN}>"


def _address(person: tuple) -> str:
    return f"{person[0]} <{person[1]}>"


def _when(text: str) -> dt.datetime:
    return dt.datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=dt.timezone.utc)


def _fill(rng: random.Random, template: str) -> str:
    people = rng.sample(COLLEAGUES, 2)
    return template.format(
        project=rng.choice(PROJECTS), system=rng.choice(SYSTEMS), city=rng.choice(CITIES), day=rng.choice(DAYS),
        dia=rng.choice(DIAS), hour=rng.randint(8, 17), num=rng.randint(2, 95), inv=f"INV-{rng.randint(3000, 8999)}",
        amount=f"{rng.randint(18, 240)},{rng.randint(10, 99)}", code=f"{rng.choice('ABCDEFGH')}{rng.randint(10000, 99999)}",
        person=people[0][0].split()[0], person2=people[1][0].split()[0])


def _sender(rng: random.Random, account: str, topic: str) -> tuple:
    if topic == "robots":
        return rng.choice(WORK_ROBOTS)
    if topic in {"home_robots", "travel", "receipts"}:
        return rng.choice(HOME_ROBOTS)
    if topic == "trabajo":
        return rng.choice(SPANISH_COLLEAGUES + [EXTERNALS[2], EXTERNALS[5]])
    if topic == "casa":
        return rng.choice([HOME_PEOPLE[0], HOME_PEOPLE[4], HOME_PEOPLE[5]])
    if account == "home":
        return rng.choice(HOME_PEOPLE[:4])
    return rng.choice(EXTERNALS if topic == "clients" and rng.random() < .6 else COLLEAGUES + EXTERNALS[:2])


def background() -> list[Mail]:
    """Template mail: realistic distractors, threads with quoted replies, generic attachments."""
    rng = random.Random(SEED)
    first, last = _when("2025-01-06 07:00"), _when("2026-11-30 18:00")
    span = int((last - first).total_seconds())
    mails: list[Mail] = []
    for account, folders in BACKGROUND.items():
        for folder, count in folders.items():
            stamps = sorted(rng.randrange(span) for _ in range(count))
            made: list[tuple[Mail, str]] = []
            for number, offset in enumerate(stamps):
                date = (first + dt.timedelta(seconds=offset)).replace(second=0)
                key = f"bg-{account}-{folder.lower()}-{number:04d}"
                sent = folder == "Sent"
                parent = None
                if made and rng.random() < .3:
                    parent, topic = rng.choice(made[-40:])
                    if topic.endswith("robots") or topic in {"travel", "receipts"}:
                        parent = None
                if parent is None:
                    topic = rng.choice(FOLDER_TOPICS[account, folder])
                    subject = _fill(rng, rng.choice(TOPICS[topic][0]))
                    other = _sender(rng, account, topic)
                    references = []
                else:
                    subject = parent.subject if parent.subject.startswith("Re: ") else "Re: " + parent.subject
                    other = parent.to[0] if parent.sender == OWNER[account] else parent.sender
                    references = [*parent.references, parent.message_id]
                # A reply in Inbox answers the owner's mail; in Sent the owner writes.
                sender, to = (OWNER[account], [other]) if sent else (other, [OWNER[account]])
                sentences = [_fill(rng, s) for s in rng.sample(TOPICS[topic][1], rng.randint(3, min(6, len(TOPICS[topic][1]))))]
                body = " ".join(sentences)
                if parent is not None:
                    quoted = parent.body.split("\n")[0].split(". ")[0].rstrip(".") + "."
                    body += f"\n\nOn {parent.date:%d %b %Y}, {parent.sender[0]} wrote:\n> {quoted}"
                cc = [rng.choice(COLLEAGUES)] if account == "work" and not topic.endswith("robots") and rng.random() < .15 else []
                mail = Mail(key, account, folder, sender, to, date, subject, body, cc=cc,
                            read=sent or rng.random() < .85, flagged=rng.random() < .025, references=references)
                if not topic.endswith("robots") and rng.random() < .06:
                    name = rng.choice(ATTACHMENT_NAMES).format(project=rng.choice(PROJECTS).lower(), n=rng.randint(100, 999))
                    text = " ".join(_fill(rng, s) for s in rng.sample(TOPICS[topic][1], 3))
                    mail.attachments.append((name, text))
                mails.append(mail)
                made.append((mail, topic))
    return mails


def N(key, account, folder, sender, date, subject, body, *, to=None, cc=(), read=True, flagged=False,
      att=(), reply_to: Mail | None = None, message_id="") -> Mail:
    sender = P[sender] if isinstance(sender, str) else sender
    recipients = [P[x] if isinstance(x, str) else x for x in (to or [account])]
    references = [*reply_to.references, reply_to.message_id] if reply_to else []
    return Mail("n-" + key, account, folder, sender, recipients, _when(date), subject, body,
                cc=[P[x] for x in cc], read=read, flagged=flagged, attachments=list(att),
                references=references, message_id=message_id)


def needles() -> list[Mail]:
    """Hand-written messages: the answers to the labelled queries and their near misses."""
    m: list[Mail] = []
    add = m.append
    W, H = "work", "home"

    # --- header lookups
    add(N("victor-1", W, "Inbox", "victor", "2025-09-02 08:15", "Pallet collection on Thursday",
          "The driver will collect the six pallets on Thursday morning. Please have the paperwork ready at the loading bay."))
    add(N("victor-2", W, "Inbox", "victor", "2026-02-17 13:05", "Customs paperwork for the Oslo shipment",
          "Customs returned the declaration because the commodity codes were missing. I have corrected them and sent the forms again."))
    add(N("victor-3", W, "Archives", "victor", "2025-05-20 10:30", "Rate card for next year",
          "Our rate card for next year is ready. Road freight goes up slightly, sea freight stays the same."))
    add(N("amara-1", W, "Inbox", "amara", "2026-01-14 09:20", "NDA draft",
          "Please find the draft attached. Tell me if any term needs changing before we send it to the other side.",
          att=[("NDA_Castellan_draft.pdf", "Mutual non-disclosure agreement. Draft for discussion. The indemnification cap "
                "shall not exceed twelve months of fees paid under the agreement. Either party may terminate with "
                "thirty days written notice.")]))
    add(N("amara-2", W, "Archives", "amara", "2026-02-02 16:45", "Signed copy",
          "Both sides have now signed. The executed copy is attached for your records.",
          att=[("NDA_Castellan_signed.pdf", "Mutual non-disclosure agreement. Executed copy. Signed by both parties "
                "on the second of February.")]))
    add(N("to-dmitri-1", W, "Sent", "work", "2026-04-09 11:10", "Container booking for May",
          "Could you hold two containers for the second week of May? I will confirm the exact weight on Monday.", to=["dmitri"]))
    add(N("to-dmitri-2", W, "Sent", "work", "2026-06-23 15:30", "Delivery address change",
          "Please note the delivery address for the next consignment has changed to the Rotterdam depot.", to=["dmitri"]))
    add(N("facilities-1", W, "Sent", "work", "2025-11-12 09:05", "Broken blind in room 14",
          "The blind in room 14 no longer goes up. Could someone take a look this week?", to=["facilities"]))
    add(N("facilities-2", W, "Inbox", "owen", "2026-03-04 14:20", "Heating in the east wing",
          "The east wing was at sixteen degrees again this morning. Can the timer be checked?", to=["facilities"], cc=["work"]))
    add(N("facilities-3", W, "Archives", "nadia", "2025-06-18 10:00", "Desk move request",
          "I would like to move to the free desk by the window on the third floor. Who do I need to ask?",
          to=["facilities"], cc=["work"]))
    walk = N("walkthrough-1", W, "Inbox", "marcus", "2026-05-11 08:40", "Quarterly safety walkthrough schedule",
             "The walkthrough of the workshop and the stores will take place next Wednesday at ten. Please keep the aisles clear.")
    add(walk)
    add(N("walkthrough-2", W, "Inbox", "helena", "2026-05-11 11:15", "Re: Quarterly safety walkthrough schedule",
          "Wednesday at ten works for the stores team. I will ask the night shift to tidy up beforehand.", reply_to=walk))
    add(N("walkthrough-foil", W, "Inbox", "marcus", "2026-05-20 09:00", "Facilities notes",
          "Notes from this week: the quarterly safety walkthrough found two blocked fire exits, both now cleared."))
    add(N("parking-1", W, "Inbox", "facilities", "2026-08-03 07:55", "Parking permit renewal for garage B",
          "Permits for garage B run out at the end of August. Reply to this message with your registration number to keep your space."))
    add(N("parking-foil", W, "Inbox", "samuel", "2026-08-05 12:10", "Lunch on Friday",
          "Friday at one suits me. By the way, did you sort out the parking permit renewal? Mine took two weeks."))
    add(N("padron-1", H, "Inbox", "pilar", "2026-01-22 18:30", "Certificado de empadronamiento",
          "Me han dicho en la oficina municipal que el documento se puede pedir por internet y llega en dos días."))
    add(N("padron-foil", H, "Inbox", "rafael", "2026-01-25 10:10", "Documentos para el contrato",
          "Para renovar el contrato necesito una copia del DNI y el certificado de empadronamiento de todos los inquilinos."))
    add(N("greta-1", W, "Archives", "greta", "2025-11-04 09:00", "Policy documents",
          "Please find the policy schedule for the coming year. Let me know if the cover levels look right."))
    add(N("greta-2", W, "Inbox", "greta", "2026-03-03 10:25", "Tidewater policy renewal",
          "Your Tidewater policy renewal is due on 1 April. The premium for the new term is 2,340 euros, a small increase on last year."))
    add(N("greta-3", W, "Inbox", "greta", "2026-03-19 15:40", "Claim reference 55-0192",
          "We have registered your claim for the water damage in the server room. An assessor will contact you this week."))
    add(N("greta-4", W, "Inbox", "greta", "2026-07-08 08:30", "Updated certificate of insurance",
          "The updated certificate naming the new warehouse is ready. I can post a paper copy if you need one."))
    add(N("greta-5", W, "Inbox", "greta", "2026-09-22 12:00", "Premium payment received",
          "Thank you, we have received the premium payment for your policy. Nothing further is needed from you."))
    for week, day in enumerate(["05-25", "06-01", "06-08", "06-15", "06-22", "06-29"]):
        add(N(f"timesheet-{week}", W, "Inbox", "hr", f"2026-{day} 07:30", "Timesheet reminder",
              "Please submit your hours for last week by noon today. Late entries delay the monthly billing run."))
    add(N("mid-plain", W, "Projects", "ingrid", "2026-04-28 16:05", "Orchard pilot feedback",
          "The pilot users liked the new search box but found the export button hard to find. Full notes to follow."))
    add(N("mid-case", W, "Finance", "carmen", "2026-10-06 09:45", "Third quarter report",
          "The third quarter report is final. Revenue is up four percent and travel costs are down.",
          message_id=f"<Q3.Report.7F3A@{MID_DOMAIN}>"))
    add(N("paolo-1", W, "Inbox", "paolo", "2026-02-10 10:00", "First mockups for the reception area",
          "Here are three directions for the reception area. The second one keeps the existing desk."))
    add(N("paolo-2", W, "Inbox", "paolo", "2026-02-24 17:20", "Revised mockups after your comments",
          "I have made the signage larger and removed the planter by the door, as you asked."))
    add(N("paolo-3", W, "Inbox", "paolo", "2026-03-09 09:35", "Fee proposal",
          "Our fee for the detailed design stage is attached. It assumes two rounds of changes to the mockups."))
    add(N("paolo-4", W, "Archives", "paolo", "2025-12-01 11:00", "Site measurements",
          "We measured the ground floor yesterday. The ceiling is lower than the drawings show."))

    # --- exact phrases, each with a near miss that has the same words apart
    add(N("phrase-keys", W, "Inbox", "raj", "2026-04-14 09:10", "Release checklist",
          "Two things are still open. We need to rotate the signing keys before the audit begins in May, and the changelog is unfinished."))
    add(N("phrase-keys-foil", W, "Inbox", "priya", "2026-04-16 14:00", "Audit preparation",
          "Before the audit we should rotate the on-call credentials. The signing ceremony needs keys from two people, so book them early."))
    add(N("phrase-neighbour", H, "Inbox", "adaeze", "2026-07-19 19:05", "While we are away",
          "We leave on Friday. I left the spare key with the neighbour at number nine, in case the plants need water."))
    add(N("phrase-neighbour-foil", H, "Inbox", "chidi", "2026-07-21 08:20", "Keys",
          "The neighbour asked whether we have a spare. I left the key under the mat with a note for her."))
    add(N("phrase-paid", W, "Finance", "carmen", "2026-05-06 10:50", "Supplier statement",
          "Looking at the statement, the March invoice was paid twice by mistake. I have asked them to refund one payment."))
    add(N("phrase-paid-foil", W, "Finance", "elena", "2026-05-08 16:15", "Ledger corrections",
          "By mistake the invoice was logged twice in the ledger. It has not been paid yet, so no refund is needed."))
    add(N("phrase-entrega", W, "Projects", "jorge", "2026-09-15 12:30", "Planificación de Saffron",
          "Malas noticias del proveedor: la entrega se retrasa dos semanas por falta de piezas. Ajusto el calendario hoy."))
    add(N("phrase-entrega-foil", W, "Projects", "lucia", "2026-09-17 09:00", "Calendario de Saffron",
          "En dos semanas se hace la entrega al cliente. Si algo se retrasa, avisad cuanto antes."))
    add(N("phrase-database", W, "Inbox", "felix", "2026-10-28 08:05", "Reminder for the weekend",
          "A reminder for whoever is on call: do not restart the database during month-end close, even if the alerts fire."))
    add(N("phrase-database-foil", W, "Inbox", "tomas", "2026-10-30 17:45", "Month-end went fine",
          "The close finished at six. We did restart the reporting database afterwards, during the quiet hours, with no problems."))
    add(N("phrase-seat", H, "Travel", "maren", "2026-06-02 20:10", "Flights booked",
          "All done. I got you a window seat on the return flight, but on the way out we are in the middle row."))
    add(N("phrase-seat-foil", H, "Travel", "jonas", "2026-06-04 07:50", "Coming back on Sunday",
          "On the return I could not get a seat by the window. The flight was nearly full when I booked."))
    add(N("phrase-projector", W, "Inbox", "beatrice", "2026-03-25 13:15", "Rooms for the training week",
          "Careful when you book: the second floor meeting room has no projector, so use the one next to the kitchen."))
    add(N("phrase-projector-foil", W, "Inbox", "owen", "2026-03-27 10:05", "Projector fixed",
          "The projector on the second floor is fixed. The small meeting room on the first floor still has no screen."))
    add(N("phrase-reset", W, "Archives", "raj", "2025-10-09 11:40", "Answer for the helpdesk page",
          "Please add this line to the page: the password reset link expires after fifteen minutes, so request it when you are ready."))
    add(N("phrase-reset-foil", W, "Archives", "nadia", "2025-10-13 15:25", "Locked out again",
          "The link in the password reset message had expired. I waited fifteen minutes and asked for another one after lunch."))
    add(N("phrase-portatil", W, "Inbox", "elena", "2026-11-03 08:50", "Taller del jueves",
          "Para el taller del jueves no hace falta traer el portátil, habrá ordenadores en la sala."))
    add(N("phrase-portatil-foil", W, "Inbox", "tomas", "2026-11-05 12:20", "Visita a la planta",
          "Hace falta traer el DNI para entrar en la planta. El portátil no, mejor dejarlo en la oficina."))
    add(N("phrase-shift-1", W, "Inbox", "owen", "2026-08-17 09:00", "Saturday",
          "Just a note to say thank you for covering my shift on Saturday. I owe you one."))
    add(N("phrase-shift-2", W, "Archives", "nadia", "2025-12-15 08:30", "Thanks",
          "Thank you for covering my shift on Saturday, the wedding was lovely. I will take yours over the holidays."))
    add(N("phrase-shift-foil", W, "Inbox", "samuel", "2026-08-19 18:00", "Rota",
          "On Saturday I am covering the late shift. Thank you for sending my schedule so early this time."))

    # --- keywords
    fork = N("kw-forklift-1", W, "Inbox", "helena", "2026-02-05 09:30", "Forklift certification for warehouse staff",
             "Four operators need their forklift certification renewed before April. The trainer can come on site for a day.")
    add(fork)
    add(N("kw-forklift-2", W, "Inbox", "marcus", "2026-02-05 13:40", "Re: Forklift certification for warehouse staff",
          "A day on site is fine. Please book the forklift certification course for the first week of March.", reply_to=fork))
    add(N("kw-forklift-foil-a", W, "Inbox", "kofi", "2026-02-11 10:10", "Forklift rental quote",
          "We can rent you a second forklift for the peak season at 310 euros a week."))
    add(N("kw-forklift-foil-b", W, "Inbox", "priya", "2026-02-12 15:00", "Security certification audit",
          "The auditors for our security certification arrive on the ninth. Evidence folders are due the week before."))
    add(N("kw-sourdough", H, "Inbox", "maren", "2026-04-03 21:15", "As promised",
          "Feed the sourdough starter every morning with equal parts flour and water, and keep the jar out of the sun."))
    add(N("kw-sourdough-foil-a", H, "Inbox", HOME_ROBOTS[0], "2026-04-06 07:00", "This week at the bakery counter",
          "New this week: a seeded sourdough loaf and a rye baguette, baked every morning."))
    add(N("kw-sourdough-foil-b", H, "Receipts", HOME_ROBOTS[0], "2026-04-08 07:00", "Your order has shipped",
          "Your gardening starter pack is on its way and should arrive within three days."))
    add(N("kw-regression", W, "Projects", "raj", "2026-06-16 10:20", "Kestrel latency regression after the cache change",
          "Since Tuesday's cache change the p95 has doubled. This looks like a latency regression in Kestrel, not a network issue."))
    add(N("kw-regression-foil", W, "Projects", "priya", "2026-06-18 11:00", "Regression tests for Tamarind",
          "The regression tests for Tamarind now run on every merge and take about twelve minutes."))
    add(N("kw-visa-1", H, "Travel", "jonas", "2026-09-01 18:40", "Before the trip",
          "Have you booked the visa appointment yet? The consulate only releases slots on Monday mornings."))
    add(N("kw-visa-2", H, "Travel", "home", "2026-09-01 20:05", "Re: Before the trip",
          "Yes, my visa appointment is on the eighteenth at the consulate. I still need new photos.", to=["jonas"]))
    add(N("kw-visa-foil", H, "Travel", "maren", "2026-09-03 09:10", "Paperwork",
          "My visa came through by post in a week, with no interview at all."))
    cocina = N("kw-cocina-1", H, "Inbox", "rafael", "2026-03-12 17:30", "Presupuesto para la reforma de la cocina",
               "Adjunto el presupuesto para la reforma de la cocina. Incluye muebles, encimera y fontanería, sin electrodomésticos.")
    add(cocina)
    add(N("kw-cocina-2", H, "Sent", "home", "2026-03-13 08:45", "Re: Presupuesto para la reforma de la cocina",
          "Gracias. El presupuesto me parece alto para una reforma tan pequeña; en la cocina no hace falta cambiar el suelo.",
          to=["rafael"], reply_to=cocina))
    add(N("kw-cocina-foil", H, "Inbox", "pilar", "2026-03-15 12:00", "Obras en el segundo",
          "Los del segundo empiezan la reforma del baño el lunes. Habrá ruido durante dos semanas."))
    add(N("kw-caldera", H, "Inbox", "rafael", "2026-10-02 09:15", "Revisión anual de la caldera",
          "El técnico hará la revisión de la caldera el día doce por la mañana. Solo tarda media hora."))
    add(N("kw-caldera-foil", H, "Inbox", "pilar", "2026-10-05 19:20", "Agua caliente",
          "Desde ayer no tenemos agua caliente en el tercero. ¿A vosotros os funciona la caldera?"))
    add(N("kw-dentist", H, "Sent", "home", "2026-05-27 08:10", "Thursday",
          "I need to reschedule the dentist on Thursday because of a work trip. Is the following week possible?",
          to=[HOME_ROBOTS[4]]))
    add(N("kw-dentist-foil", H, "Inbox", "adaeze", "2026-05-29 16:30", "Teeth",
          "The dentist says your father needs a crown. Two visits, three weeks apart."))
    add(N("kw-inventory", W, "Archives", "helena", "2025-12-10 14:50", "Year-end stock take",
          "The warehouse inventory count shows a discrepancy of 212 units against the system, mostly in aisle seven."))
    add(N("kw-inventory-foil", W, "Archives", "samuel", "2025-12-12 09:25", "Stock system upgrade",
          "The new inventory module goes live in January. The warehouse team gets training the week before."))
    add(N("kw-marathon", H, "Inbox", "jonas", "2026-01-08 06:50", "Sixteen weeks to go",
          "Here is the marathon training plan I used last year: three short runs in the week and a long one on Sunday."))
    add(N("kw-marathon-foil", H, "Inbox", "chidi", "2026-01-10 10:00", "Sunday",
          "I watched the marathon on television all morning. No plan for the afternoon, come over if you like."))
    add(N("kw-escrow", W, "Projects", "amara", "2026-07-21 11:30", "Bluefin source code",
          "The client wants an escrow agreement for the Bluefin source code. I can adapt the one we used two years ago."))
    add(N("kw-escrow-foil", W, "Projects", "ingrid", "2026-07-23 15:10", "Bluefin support terms",
          "We reached agreement on the Bluefin support hours: weekdays from eight to six."))

    # --- unread, flagged and folder-scoped
    for i, (date, subject, body, read) in enumerate([
            ("2026-01-12 09:00", "Storage quota", "Your team is at ninety percent of its storage quota. Shall I raise it?", True),
            ("2026-02-09 10:30", "Region migration", "We will move your buckets to the new region in March. No downtime is expected.", True),
            ("2026-04-20 14:15", "Support plan options", "Here are the three support plans we discussed, with response times for each.", True),
            ("2026-06-01 08:45", "Outage follow-up", "The outage on Saturday was caused by a faulty switch. A full report will follow.", True),
            ("2026-11-10 11:05", "Reserved capacity offer", "If you commit to two years we can offer reserved capacity at a lower rate.", False),
            ("2026-11-24 16:20", "Workshop invitation", "We are running a hands-on workshop in Lisbon in January. Would two of your engineers like to come?", False)]):
        add(N(f"hiro-{i}", W, "Inbox", "hiro", date, subject, body, read=read))
    for i, (who, folder, date, body, read) in enumerate([
            ("amara", "Inbox", "2026-05-12 10:00", "I would remove the penalty clause altogether; it will only slow the negotiation down.", True),
            ("victor", "Inbox", "2026-05-13 09:20", "Our standard terms include a penalty clause for late collection, but we rarely apply it.", True),
            ("carmen", "Finance", "2026-05-14 12:45", "Finance cannot accept a penalty clause without a ceiling on the amount.", True),
            ("ingrid", "Projects", "2026-11-18 17:30", "The supplier has now invoked the penalty clause. We need to answer by Friday.", False)]):
        add(N(f"penalty-{i}", W, folder, who, date, "Contract terms" if i < 3 else "Urgent: supplier letter", body, read=read))
    for i, (date, read) in enumerate([("2026-07-03 06:00", True), ("2026-08-04 06:00", True), ("2026-09-03 06:00", True),
                                      ("2026-10-05 06:00", False), ("2026-11-04 06:00", False)]):
        add(N(f"remittance-{i}", W, "Finance", EXTERNALS[1], date, f"Remittance advice {4100 + i}",
              "Payment for last month's invoices was released today. The breakdown by invoice is below.", read=read))
    for i, (date, subject, body, read) in enumerate([
            ("2026-01-30 10:00", "Modelo trimestral", "Ya está presentado el modelo del cuarto trimestre. No hay nada que pagar.", True),
            ("2026-04-08 12:30", "Recordatorio", "Recuerda enviarme las facturas de gastos antes del día quince.", True),
            ("2026-07-06 09:40", "Cambio de horario", "En agosto el despacho abre solo por las mañanas.", True),
            ("2026-11-20 13:10", "Documentación pendiente", "Me falta el certificado de retenciones del banco para cerrar el año.", False)]):
        add(N(f"isabel-{i}", H, "Inbox", "isabel", date, subject, body, read=read))
    for i, (date, subject, body, flagged) in enumerate([
            ("2026-02-03 09:00", "Planos de la reforma", "Te envío los planos con la distribución nueva de la planta baja.", False),
            ("2026-02-20 11:30", "Licencia", "Ya hemos presentado la solicitud. Suelen tardar unos dos meses en contestar.", True),
            ("2026-03-18 16:00", "Visita de obra", "Podemos vernos en la obra el jueves a primera hora.", False),
            ("2026-05-05 10:15", "Cambios en la fachada", "El técnico municipal pide cambiar el color de la fachada. Te llamo y lo vemos.", True),
            ("2026-06-11 13:45", "Certificado final", "La obra está terminada y tengo el certificado final firmado.", False)]):
        add(N(f"sofia-{i}", H, "Inbox", "sofia", date, subject, body, flagged=flagged))
    for i, (who, folder, date, body, flagged) in enumerate([
            ("maren", "Travel", "2026-06-10 07:30", "I have printed your boarding pass as well, just in case your phone dies.", True),
            ("jonas", "Travel", "2026-06-11 22:00", "They would not let me through with the boarding pass on my watch, so bring your phone.", False),
            ("chidi", "Inbox", "2026-06-12 06:15", "Did you remember your boarding pass this time? Safe flight!", False)]):
        add(N(f"boarding-{i}", H, folder, who, date, "Friday's flight", body, flagged=flagged))
    for i, (who, date, subject, flagged) in enumerate([
            ("hr", "2026-03-02 08:00", "Action required: confirm your tax details", True),
            ("security", "2026-06-15 08:00", "Action required: review two held messages", False),
            ("hr", "2026-09-07 08:00", "Action required: choose your benefits for next year", True),
            ("facilities", "2026-10-12 08:00", "Action required: collect your new access card", False)]):
        add(N(f"action-{i}", W, "Inbox", who, date, subject,
              "Please complete this step by the end of the week. It takes about five minutes.", flagged=flagged))
    add(N("flag-week-1", W, "Inbox", "yuki", "2026-04-07 10:00", "Draft for the board",
          "Here is the draft for the board. I would like your comments on section two in particular.", flagged=True))
    add(N("flag-week-2", H, "Inbox", "adaeze", "2026-04-10 19:30", "Papers for the notary",
          "The notary needs the original deeds and both our identity cards on the twentieth.", flagged=True))
    for i, (who, folder, date, body) in enumerate([
            ("felix", "Projects", "2026-08-10 09:00", "The Quillon handover is planned for the last week of August. I will write the runbook first."),
            ("ingrid", "Projects", "2026-08-25 15:30", "Notes from the Quillon handover session: two open questions on monitoring, otherwise complete."),
            ("felix", "Inbox", "2026-08-27 10:10", "One more thing after the Quillon handover: the old dashboards can be deleted next month."),
            ("samuel", "Archives", "2025-07-14 11:00", "For the record, the first Quillon handover to operations happened last July.")]):
        add(N(f"handover-{i}", W, folder, who, date, "Quillon operations", body))
    for i, (folder, date, subject, body) in enumerate([
            ("Archives", "2025-08-12 09:10", "Damaged crates", "Three crates arrived with crushed corners. Photographs are on their way."),
            ("Archives", "2025-10-21 14:00", "Winter schedule", "From November we sail twice a week instead of three times."),
            ("Inbox", "2026-03-30 08:20", "Port strike", "The strike in the port will delay next week's sailing by at least two days."),
            ("Inbox", "2026-05-18 12:40", "New tracking portal", "You can now follow every consignment in our new tracking portal."),
            ("Inbox", "2026-09-09 10:05", "Fuel surcharge", "A fuel surcharge of three percent applies from October.")]):
        add(N(f"dmitri-{i}", W, folder, "dmitri", date, subject, body))
    for i, (account, folder, who, date, subject, body) in enumerate([
            (H, "Receipts", HOME_ROBOTS[0], "2026-02-14 10:00", "Your new kettle", "Your kettle comes with a two-year warranty. Keep this message as proof of purchase."),
            (H, "Receipts", HOME_ROBOTS[0], "2026-05-22 10:00", "Washing machine delivery", "The washing machine is covered by a five-year warranty on the motor."),
            (H, "Receipts", HOME_ROBOTS[0], "2026-08-30 10:00", "Headphones order", "To use the warranty, register the headphones within thirty days."),
            (H, "Inbox", "chidi", "2026-06-05 20:15", "Your old phone", "Is the phone you gave me still under warranty? The screen has started to flicker."),
            (W, "Inbox", "nadia", "2026-06-08 09:30", "Monitor fault", "The supplier says the monitor is out of warranty, so we would have to pay for the repair.")]):
        add(N(f"warranty-{i}", account, folder, who, date, subject, body))
    for i, (account, folder, who, date, subject) in enumerate([
            (H, "Travel", "maren", "2026-06-01 18:00", "Itinerary for Porto"),
            (H, "Travel", HOME_ROBOTS[1], "2026-10-14 07:00", "Your itinerary: Valencia return"),
            (H, "Inbox", "jonas", "2026-06-03 12:00", "Draft itinerary, what do you think?"),
            (W, "Inbox", "beatrice", "2026-09-28 09:00", "Itinerary for the Oslo conference")]):
        add(N(f"itinerary-{i}", account, folder, who, date, subject,
              "Day one is travel and check-in, day two is free until the evening, and we come back on day four."))

    # --- attachment file names
    add(N("att-lease", H, "Inbox", "rafael", "2026-01-05 10:00", "Contract for this year",
          "The new contract is attached. Please sign both copies and return one to me.",
          att=[("lease-agreement-2026.pdf", "Residential tenancy agreement for the calendar year. Monthly instalments are payable in advance.")]))
    add(N("att-lease-old", H, "Archives", "rafael", "2025-01-08 10:00", "Contract",
          "Here is last year's contract for your files.",
          att=[("lease-agreement-2025.pdf", "Residential tenancy agreement for the previous calendar year.")]))
    add(N("att-lease-foil", H, "Sent", "home", "2026-01-07 21:00", "Signed",
          "I have signed lease-agreement-2026.pdf and will drop the paper copy off tomorrow.", to=["rafael"]))
    add(N("att-headcount", W, "Finance", "beatrice", "2026-10-19 15:00", "Plan for next quarter",
          "The plan is attached. Two of the roles are still subject to approval.",
          att=[("Q4_headcount_plan.xlsx", "Team | Current | Planned\nPlatform | 9 | 11\nSupport | 6 | 6\nDesign | 3 | 4")]))
    add(N("att-headcount-foil", W, "Finance", "beatrice", "2026-07-20 15:00", "Plan for the summer",
          "The plan for the third quarter is attached.",
          att=[("Q3_headcount_plan.xlsx", "Team | Current | Planned\nPlatform | 8 | 9\nSupport | 6 | 6")]))
    visit = N("att-checklist-1", W, "Projects", "ingrid", "2026-05-04 09:00", "Before we go",
              "Everything we need to look at on the day is in the attached list.",
              att=[("Site visit checklist.docx", "Access badges. Safety shoes. Camera. Measure the loading dock. Check the fibre entry point.")])
    add(visit)
    add(N("att-checklist-2", W, "Sent", "work", "2026-05-04 11:30", "Fwd: Before we go",
          "Forwarding Ingrid's list so you have it for Thursday.", to=["samuel"],
          att=[("Site visit checklist.docx", "Access badges. Safety shoes. Camera. Measure the loading dock. Check the fibre entry point.")]))
    add(N("att-floorplan-1", W, "Inbox", "paolo", "2026-04-02 10:00", "Second level",
          "The drawing for the second level is attached, with the new partition walls in red.",
          att=[("floorplan-level2.pdf", "Second level. Scale one to one hundred. Partition walls shown in red.")]))
    add(N("att-floorplan-2", W, "Archives", "facilities", "2025-09-30 14:00", "Desk layout",
          "A first layout for the open area. Comments welcome until Friday.",
          att=[("office-floorplan-draft.pdf", "Open area. Forty-two desks. Two quiet rooms. One print corner.")]))
    for month in ("09", "10"):
        add(N(f"att-payslip-{month}", W, "Inbox", "payroll", f"2026-{month}-28 06:00", "Your monthly statement",
              "Your statement for this month is attached. Contact us within ten days if anything looks wrong.",
              att=[(f"payslip-2026-{month}.pdf", "Gross salary. Income tax withheld. Social security. Net amount transferred.")]))
    add(N("att-recon", W, "Finance", "elena", "2026-11-06 12:00", "October close",
          "October is closed. The workings are attached; two items are still open.",
          att=[("bank-reconciliation-oct.xlsx", "Date | Description | Ledger | Bank\n31 Oct | Balance | 48210 | 48190\nOpen item | Card fee | 20 | 0")]))
    add(N("att-recon-foil", W, "Finance", "carmen", "2026-11-09 09:30", "Open items",
          "Thanks. I will clear the two open items from the reconciliation this week."))
    add(N("att-factura", H, "Inbox", "isabel", "2026-09-30 11:00", "Mi factura del trimestre",
          "Te adjunto mi factura por los servicios del tercer trimestre.",
          att=[("factura-gestoria-0457.pdf", "Servicios de asesoría fiscal. Tercer trimestre. Base imponible e impuestos.")]))
    add(N("att-factura-foil", H, "Inbox", "isabel", "2026-06-30 11:00", "Mi factura del trimestre",
          "Te adjunto mi factura por los servicios del segundo trimestre.",
          att=[("factura-gestoria-0456.pdf", "Servicios de asesoría fiscal. Segundo trimestre. Base imponible e impuestos.")]))
    add(N("att-ferry", H, "Travel", HOME_ROBOTS[1], "2026-06-09 07:00", "Your tickets",
          "Your tickets are attached. Please arrive at the terminal forty minutes before departure.",
          att=[("ferry-ticket-0613.pdf", "Foot passenger. One adult. Outward crossing in the morning.")]))
    add(N("att-sensor", W, "Projects", "raj", "2026-08-12 17:00", "Readings",
          "Raw readings from the test rig are attached, one row per minute.",
          att=[("sensor-export-week32.csv", "minute,celsius,humidity\n1,21.4,40\n2,21.5,40\n3,21.7,41\n")]))
    add(N("att-sensor-foil", W, "Projects", "raj", "2026-08-05 17:00", "Readings",
          "Raw readings from the test rig are attached, one row per minute.",
          att=[("sensor-export-week31.csv", "minute,celsius,humidity\n1,20.9,42\n2,21.0,42\n3,21.0,42\n")]))

    # --- words that occur only inside an attachment (amara-1 covers the first PDF)
    add(N("in-thermostat", H, "Receipts", HOME_ROBOTS[0], "2026-11-02 10:00", "Your order: installation guide",
          "The installation guide for your purchase is attached.",
          att=[("installation-guide.pdf", "Wall thermostat model TR-4410. Switch off the mains before removing the cover. "
                "Connect the two control wires to the terminals marked A and B.")]))
    add(N("in-penalizacion", W, "Projects", "jorge", "2026-10-13 10:30", "Contrato del proveedor",
          "Adjunto la versión que nos ha enviado el proveedor. Hay que leerla con calma.",
          att=[("contrato-suministro.pdf", "Contrato de suministro. Se aplicará una penalización por demora del uno por "
                "ciento semanal sobre el importe de las unidades no entregadas.")]))
    add(N("in-evacuation", W, "Inbox", "facilities", "2026-02-26 09:00", "Updated plan for the building",
          "The updated plan is attached. Please read it before the drill next month.",
          att=[("fire-safety-plan.pdf", "On hearing the alarm leave by the nearest stairs. The evacuation assembly point "
                "is the car park behind the bicycle shelter. Do not use the lifts.")]))
    add(N("in-probation", W, "Archives", "beatrice", "2025-03-11 14:00", "Offer for the new designer",
          "The offer letter is attached for your approval before it goes out.",
          att=[("offer-letter.docx", "We are pleased to offer you the position of senior designer. The probation period is "
                "six months. Either side may end the contract with two weeks notice during that time.")]))
    add(N("in-honorarium", W, "Inbox", "yuki", "2026-09-14 11:20", "Plan for the user day",
          "First plan for the user day attached. Budget figures are rough.",
          att=[("user-day-plan.docx", "Venue hire and catering for one hundred and twenty guests. The keynote speaker "
                "receives an honorarium and travel costs. Recording is optional.")]))
    add(N("in-asamblea", H, "Inbox", "pilar", "2026-02-08 18:00", "Convocatoria",
          "Te paso la convocatoria por si no la has visto en el buzón.",
          att=[("convocatoria.docx", "Se convoca la asamblea de vecinos para el día veinte. Orden del día: cuentas del año, "
                "pintura de la escalera y ruegos y preguntas.")]))
    add(N("in-rollback", W, "Projects", "felix", "2026-07-07 16:40", "Runbook",
          "The runbook for the Marlin release is attached. Shout if a step is unclear.",
          att=[("marlin-runbook.docx", "Step four. If the smoke test fails, start the rollback procedure. Verify the "
                "checksum of the previous package before reinstalling it.")]))
    add(N("in-glasswing", W, "Finance", "carmen", "2026-04-21 10:10", "Cost centres",
          "The current list of cost centres is attached, with owners.",
          att=[("cost-centres.xlsx", "Code | Name | Owner\n7740 | Office move | Marcus\n7741 | Glasswing retrofit | Helena\n7742 | Fleet renewal | Samuel")]))
    add(N("in-palletjack", W, "Archives", "helena", "2025-11-27 13:30", "Equipment register",
          "This is the register we will use for the stock take.",
          att=[("equipment-register.xlsx", "Item | Quantity | Location\nPallet jack | 6 | Bay two\nShrink wrap dispenser | 4 | Bay one\nLadder | 3 | Stores")]))
    add(N("in-dietas", W, "Finance", "lucia", "2026-06-29 09:50", "Gastos del viaje",
          "Te envío la hoja de gastos del viaje a Lyon para que la apruebes.",
          att=[("gastos-lyon.xlsx", "Concepto | Importe\nDietas | 186\nKilometraje | 74\nPeajes | 23")]))
    add(N("in-sku", W, "Inbox", "kofi", "2026-10-01 08:30", "Price list from October",
          "Our new price list is attached. Prices are valid until the end of the year.",
          att=[("price-list.xlsx", "Code | Description | Price\nSKU-88213 | Hinged lid container | 4.20\nSKU-88214 | Stacking crate | 6.75")]))

    # --- messages the paraphrase queries describe
    add(N("para-lift", W, "Inbox", "marcus", "2026-06-22 08:10", "Building C",
          "The elevator in building C has broken down again. Engineers are booked for Thursday morning; until then please use the stairs or the goods entrance at the back."))
    add(N("para-boiler", H, "Inbox", "rafael", "2026-10-08 12:00", "Heating",
          "The boiler technician will come on Tuesday the 14th between nine and eleven. Someone needs to be at home to let him in."))
    add(N("para-office-days", W, "Inbox", "beatrice", "2026-09-01 09:00", "Change to working arrangements",
          "From October everyone is expected on site on Tuesdays and Thursdays. The other days can be worked from home with your manager's agreement."))
    add(N("para-card", W, "Finance", "carmen", "2026-07-15 10:35", "Card statement",
          "The company credit card was charged twice for the hotel in Rotterdam. I have asked the bank to reverse the duplicate transaction."))
    add(N("para-leaving", W, "Inbox", "yuki", "2026-11-12 17:00", "Some news",
          "After six years I have decided to leave Meridian at the end of January. My last day will be the 30th, and Samuel will take over my projects."))
    add(N("para-kids", H, "Inbox", "chidi", "2026-05-16 13:20", "Saturday",
          "Can you pick the kids up from swimming at four? I am stuck at the garage waiting for the car."))
    add(N("para-prices", W, "Inbox", "kumo", "2026-11-05 07:00", "Pricing update for 2027",
          "From January our storage rates will rise by eight percent. Existing commitments keep the current rate until they expire."))
    add(N("para-laptop", W, "Inbox", "nadia", "2026-04-22 09:15", "Laptop",
          "My laptop screen cracked when it fell off the desk this morning. Is there a loan machine I can use while it is being replaced?"))
    add(N("para-school", H, "Inbox", "school", "2026-04-27 15:00", "Class 4 on 12 May",
          "Year 4 will visit the science museum on 12 May. Please return the signed consent form and six euros by Friday."))
    add(N("para-renta", H, "Inbox", "isabel", "2026-05-25 11:45", "Declaración",
          "Ya he presentado tu declaración de la renta. Te devolverán 412 euros en unas semanas."))
    add(N("para-fiebre", W, "Inbox", "lucia", "2026-10-20 07:40", "Mañana",
          "Mañana no podré ir a la oficina porque mi hija tiene fiebre. Estaré conectada desde casa a partir de las diez."))
    add(N("para-subida", H, "Inbox", "rafael", "2026-11-16 10:00", "Actualización",
          "A partir de enero la mensualidad del piso pasará a 980 euros, según la cláusula de actualización del contrato."))

    # --- messages the misspelt queries look for
    scaffold = N("typo-scaffolding-1", W, "Inbox", "marcus", "2026-03-10 08:00", "North facade",
                 "The scaffolding inspection on the north facade is booked for Friday. Nobody may climb it before then.")
    add(scaffold)
    second = N("typo-scaffolding-2", W, "Inbox", "helena", "2026-03-10 09:30", "Re: North facade",
               "Understood. Who signs off the scaffolding inspection, the contractor or us?", reply_to=scaffold)
    add(second)
    add(N("typo-scaffolding-3", W, "Inbox", "marcus", "2026-03-10 10:15", "Re: North facade",
          "The contractor signs the scaffolding inspection report and we keep a copy.", reply_to=second))
    add(N("typo-anniversary", H, "Inbox", "adaeze", "2026-08-20 19:00", "The fourteenth",
          "I have booked a table for our anniversary dinner on the fourteenth, eight o'clock at the place by the harbour."))
    add(N("typo-prescription", H, "Inbox", HOME_ROBOTS[4], "2026-03-23 08:00", "Ready to collect",
          "Your prescription refill is ready to collect from the pharmacy counter. Bring your health card."))
    add(N("typo-glacier", H, "Travel", "jonas", "2026-05-30 21:30", "Norway plans",
          "We need a glacier hiking permit for the second day. The guide can arrange it if we send our names by Friday."))
    for i, date in enumerate(["2026-09-08 09:00", "2026-09-15 09:00", "2026-09-22 09:00"]):
        add(N(f"typo-fisio-{i}", H, "Inbox", "physio", date, "Recordatorio de cita",
              "Le recordamos su sesión de fisioterapia para la rodilla mañana a las seis de la tarde."))
    for i, (who, date, body) in enumerate([
            ("bank", "2026-02-16 10:00", "The mortgage valuation of the flat is booked for the twenty-third. The surveyor needs access to every room."),
            ("bank", "2026-02-24 10:00", "The mortgage valuation came back at the asking price, so the application can proceed."),
            ("chidi", "2026-02-25 20:00", "Good news about the mortgage valuation! When do you get the keys?")]):
        add(N(f"typo-mortgage-{i}", H, "Inbox", who, date, "The flat", body))
    add(N("typo-wheelchair", W, "Inbox", "facilities", "2026-06-30 14:00", "Entrance works",
          "During the works wheelchair access to the building is through the side door on the car park."))
    for i, date in enumerate(["2026-10-05 07:00", "2026-10-12 07:00", "2026-10-19 07:00"]):
        add(N(f"typo-quarantine-{i}", W, "Inbox", "security", date, "Held messages this week",
              f"There are {3 + i} messages in your quarantine mailbox. They are deleted automatically after fourteen days."))
    add(N("typo-ayuntamiento", H, "Inbox", "sofia", "2026-04-15 12:00", "Buenas noticias",
          "El ayuntamiento ha concedido la licencia de obras. Podemos empezar en cuanto pagues la tasa."))
    retro = N("typo-retro-0", W, "Projects", "priya", "2026-11-02 09:00", "Halcyon wrap-up",
              "I would like to hold the Halcyon retrospective next week while it is still fresh. Ninety minutes should do.")
    add(retro)
    previous = retro
    for i, (who, date, body) in enumerate([
            ("felix", "2026-11-02 10:20", "Tuesday afternoon suits me for the Halcyon retrospective."),
            ("ingrid", "2026-11-02 11:05", "Can we invite support to the Halcyon retrospective as well? They saw most of the incidents."),
            ("priya", "2026-11-02 13:40", "Yes, support is welcome. The Halcyon retrospective is on Tuesday at two.")], 1):
        previous = N(f"typo-retro-{i}", W, "Projects", who, date, "Re: Halcyon wrap-up", body, reply_to=previous)
        add(previous)
    return m


def corpus() -> list[Mail]:
    mails = background() + needles()
    mails.sort(key=lambda mail: (mail.account, mail.folder, mail.date, mail.key))
    return mails


# ---------------------------------------------------------------- attachments and mbox


def _zip(files: dict[str, str]) -> bytes:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", zipfile.ZIP_STORED) as archive:
        for name, content in files.items():
            archive.writestr(zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0)), content.encode("utf-8"))
    return data.getvalue()


def _xml_text(value: str) -> str:
    return value.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def make_docx(text: str) -> bytes:
    w = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
    paragraphs = "".join(f"<w:p><w:r><w:t xml:space=\"preserve\">{_xml_text(p)}</w:t></w:r></w:p>"
                         for p in re.split(r"(?<=\.) ", text))
    return _zip({
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                               '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               '<Default Extension="xml" ContentType="application/xml"/><Override PartName="/word/document.xml" '
                               'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/></Types>',
        "_rels/.rels": '<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
                       'Target="word/document.xml"/></Relationships>',
        "word/document.xml": f'<?xml version="1.0" encoding="UTF-8"?><w:document xmlns:w="{w}"><w:body>{paragraphs}</w:body></w:document>',
    })


def make_xlsx(text: str) -> bytes:
    """One sheet; rows are lines and cells are separated by ' | '. Numbers stay numeric."""
    rows = ""
    for line in text.splitlines():
        cells = ""
        for cell in line.split(" | "):
            cells += (f"<c><v>{cell}</v></c>" if re.fullmatch(r"-?\d+(\.\d+)?", cell)
                      else f'<c t="inlineStr"><is><t>{_xml_text(cell)}</t></is></c>')
        rows += f"<row>{cells}</row>"
    main = "http://schemas.openxmlformats.org/spreadsheetml/2006/main"
    rel = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
    return _zip({
        "[Content_Types].xml": '<?xml version="1.0" encoding="UTF-8"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
                               '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
                               '<Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" '
                               'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
                               '<Override PartName="/xl/worksheets/sheet1.xml" '
                               'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/></Types>',
        "_rels/.rels": f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                       f'<Relationship Id="rId1" Type="{rel}/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        "xl/workbook.xml": f'<?xml version="1.0" encoding="UTF-8"?><workbook xmlns="{main}" xmlns:r="{rel}"><sheets>'
                           '<sheet name="Sheet1" sheetId="1" r:id="rId1"/></sheets></workbook>',
        "xl/_rels/workbook.xml.rels": f'<?xml version="1.0" encoding="UTF-8"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
                                      f'<Relationship Id="rId1" Type="{rel}/worksheet" Target="worksheets/sheet1.xml"/></Relationships>',
        "xl/worksheets/sheet1.xml": f'<?xml version="1.0" encoding="UTF-8"?><worksheet xmlns="{main}"><sheetData>{rows}</sheetData></worksheet>',
    })


def make_pdf(text: str) -> bytes:
    """A one-page text PDF (Helvetica, WinAnsi), written by hand so it stays byte-stable."""
    lines, line = [], ""
    for word in text.split():
        if len(line) + len(word) + 1 > 80:
            lines.append(line)
            line = word
        else:
            line = f"{line} {word}".strip()
    lines.append(line)
    escaped = [l.encode("cp1252").replace(b"\\", b"\\\\").replace(b"(", b"\\(").replace(b")", b"\\)") for l in lines]
    stream = b"BT /F1 11 Tf 14 TL 56 780 Td\n" + b"".join(b"(" + l + b") Tj T*\n" for l in escaped) + b"ET\n"
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 595 842] /Contents 4 0 R /Resources << /Font << /F1 5 0 R >> >> >>",
        b"<< /Length " + str(len(stream)).encode() + b" >>\nstream\n" + stream + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica /Encoding /WinAnsiEncoding >>",
    ]
    out, offsets = b"%PDF-1.4\n", []
    for number, body in enumerate(objects, 1):
        offsets.append(len(out))
        out += str(number).encode() + b" 0 obj\n" + body + b"\nendobj\n"
    xref = len(out)
    out += b"xref\n0 6\n0000000000 65535 f \n" + b"".join(f"{o:010d} 00000 n \n".encode() for o in offsets)
    return out + b"trailer\n<< /Size 6 /Root 1 0 R >>\nstartxref\n" + str(xref).encode() + b"\n%%EOF\n"


_KINDS = {
    ".pdf": (make_pdf, "application", "pdf"),
    ".docx": (make_docx, "application", "vnd.openxmlformats-officedocument.wordprocessingml.document"),
    ".xlsx": (make_xlsx, "application", "vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
    ".txt": (lambda text: text.encode("utf-8"), "text", "plain"),
    ".csv": (lambda text: text.encode("utf-8"), "text", "csv"),
}


def to_bytes(mail: Mail) -> bytes:
    """One mbox entry, with the status headers Thunderbird keeps in local folders."""
    message = EmailMessage()
    message["From"] = _address(mail.sender)
    message["To"] = ", ".join(_address(p) for p in mail.to)
    if mail.cc:
        message["Cc"] = ", ".join(_address(p) for p in mail.cc)
    message["Subject"] = mail.subject
    message["Date"] = mail.date.strftime("%a, %d %b %Y %H:%M:%S +0000")
    message["Message-ID"] = mail.message_id
    if mail.references:
        message["In-Reply-To"] = mail.references[-1]
        message["References"] = " ".join(mail.references)
    message.set_content(mail.body + "\n")
    for name, text in mail.attachments:
        build, maintype, subtype = _KINDS[Path(name).suffix]
        message.add_attachment(build(text), maintype=maintype, subtype=subtype, filename=name)
    if mail.attachments:
        message.set_boundary(f"=-h2h-{hashlib.sha1(mail.key.encode()).hexdigest()[:24]}")
    # X-Mozilla-Status: 0x1 read, 0x4 starred. Status2 0x10000000 is the
    # "has attachment" flag Thunderbird sets once it has seen the MIME structure.
    status = f"X-Mozilla-Status: {(1 if mail.read else 0) | (4 if mail.flagged else 0):04x}\n" \
             f"X-Mozilla-Status2: {0x10000000 if mail.attachments else 0:08x}\n"
    raw = re.sub(rb"(?m)^(>*From )", rb">\1", message.as_bytes())
    return f"From - {mail.date:%a %b %d %H:%M:%S %Y}\n{status}".encode() + raw.rstrip(b"\n") + b"\n\n"


def account_prefs() -> dict:
    """Thunderbird preferences declaring the two accounts as offline POP3 stores."""
    prefs = {"mail.accountmanager.accounts": "account1,account2,account3",
             "mail.accountmanager.defaultaccount": "account1",
             "mail.accountmanager.localfoldersserver": "server3",
             "mail.account.account3.server": "server3",
             "mail.server.server3.type": "none", "mail.server.server3.hostname": "Local Folders",
             "mail.server.server3.name": "Local Folders", "mail.server.server3.userName": "nobody",
             "mail.server.server3.directory-rel": "[ProfD]Mail/Local Folders"}
    for number, (account, directory) in enumerate(ACCOUNTS.items(), 1):
        name, address = OWNER[account]
        prefs.update({
            f"mail.account.account{number}.server": f"server{number}",
            f"mail.account.account{number}.identities": f"id{number}",
            f"mail.identity.id{number}.fullName": name, f"mail.identity.id{number}.useremail": address,
            f"mail.server.server{number}.type": "pop3", f"mail.server.server{number}.hostname": directory,
            f"mail.server.server{number}.userName": address.split("@")[0],
            f"mail.server.server{number}.name": account.title(),
            f"mail.server.server{number}.directory-rel": f"[ProfD]Mail/{directory}",
            f"mail.server.server{number}.check_new_mail": False,
            f"mail.server.server{number}.login_at_startup": False,
            f"mail.server.server{number}.download_on_biff": False,
        })
    return prefs


def write_corpus(root: Path, mails: list[Mail] | None = None) -> dict:
    """Write profile/Mail/<account>/<folder> mbox files, prefs.js and queries.json under root."""
    mails = corpus() if mails is None else mails
    profile = root / "profile"
    digest, counts = hashlib.sha256(), {}
    for account, directory in ACCOUNTS.items():
        (profile / "Mail" / directory).mkdir(parents=True)
        for folder in BACKGROUND[account]:
            data = b"".join(to_bytes(mail) for mail in mails if (mail.account, mail.folder) == (account, folder))
            (profile / "Mail" / directory / folder).write_bytes(data)
            # The empty summary marks the file as a mail folder for this project's
            # indexer; Thunderbird gets a copy without it and builds its own.
            (profile / "Mail" / directory / (folder + ".msf")).touch()
            digest.update(data)
            counts[f"{directory}/{folder}"] = sum((mail.account, mail.folder) == (account, folder) for mail in mails)
    (profile / "prefs.js").write_text("".join(
        f"user_pref({json.dumps(key)}, {json.dumps(value)});\n" for key, value in account_prefs().items()), encoding="utf-8")
    labelled = cases(mails)
    (root / "queries.json").write_text(json.dumps({
        "corpus_version": CORPUS_VERSION, "k": K, "categories": CATEGORIES,
        "expected_answer_rule": EXPECTED_ANSWER_RULE, "cases": labelled}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {"profile": str(profile), "queries": str(root / "queries.json"), "messages": len(mails),
            "folders": counts, "attachments": sum(len(mail.attachments) for mail in mails),
            "cases": len(labelled), "mbox_sha256": digest.hexdigest()}


# ---------------------------------------------------------------- labelled queries


def fold(text: str) -> str:
    return "".join(c for c in unicodedata.normalize("NFKD", text) if not unicodedata.combining(c)).casefold()


@functools.lru_cache(maxsize=None)
def words(text: str) -> tuple[str, ...]:
    return tuple(re.findall(r"[0-9a-z]+", fold(text)))


@functools.lru_cache(maxsize=None)
def unquoted(body: str) -> str:
    return "\n".join(line for line in body.splitlines()
                     if not line.startswith(">") and not re.fullmatch(r"On .{5,80} wrote:", line))


def _spec(identifier, category, intent, **conditions) -> dict:
    return {"id": identifier, "category": category, "intent": intent, **conditions}


def specs() -> list[dict]:
    """Every labelled query. Conditions are what the user asked for, not a tool call."""
    c = _spec
    work, home = "work", "home"
    return [
        # header
        c("header-sender-address", "header", "Mail from victor@northwind-logistics.example.test", sender=P["victor"][1]),
        c("header-sender-name", "header", "Mail from Amara Nwosu", sender="Amara Nwosu"),
        c("header-recipient-address", "header", "Mail sent to dvolkov@baltic-freight.example.test", recipient=P["dmitri"][1]),
        c("header-recipient-list", "header", "Mail addressed to facilities@meridian.example.test", recipient=P["facilities"][1]),
        c("header-subject-walkthrough", "header", "Subject contains: quarterly safety walkthrough", subject="quarterly safety walkthrough"),
        c("header-subject-parking", "header", "Subject contains: parking permit renewal", subject="parking permit renewal"),
        c("header-subject-spanish", "header", "Asunto: certificado empadronamiento", subject="certificado empadronamiento"),
        c("header-sender-dates", "header", "Mail from greta.holm@tidewater-insurance.example.test in March 2026",
          sender=P["greta"][1], after="2026-03-01", before="2026-03-31"),
        c("header-subject-dates", "header", "Subject 'timesheet reminder' between 8 and 14 June 2026",
          subject="timesheet reminder", after="2026-06-08", before="2026-06-14"),
        c("header-message-id", "header", "The message with a given Message-ID", message_id=f"<n-mid-plain@{MID_DOMAIN}>"),
        c("header-message-id-case", "header", "The message with a mixed-case Message-ID", message_id=f"<Q3.Report.7F3A@{MID_DOMAIN}>"),
        c("header-sender-subject", "header", "Mail from p.ricci@fornace-design.example.test with 'mockups' in the subject",
          sender=P["paolo"][1], subject="mockups"),
        # phrase
        c("phrase-signing-keys", "phrase", "Exact phrase", text="rotate the signing keys before the audit", phrase=True),
        c("phrase-spare-key", "phrase", "Exact phrase", text="left the spare key with the neighbour", phrase=True),
        c("phrase-paid-twice", "phrase", "Exact phrase", text="invoice was paid twice by mistake", phrase=True),
        c("phrase-entrega", "phrase", "Frase exacta", text="la entrega se retrasa dos semanas", phrase=True),
        c("phrase-database", "phrase", "Exact phrase", text="do not restart the database during month-end close", phrase=True),
        c("phrase-window-seat", "phrase", "Exact phrase", text="window seat on the return flight", phrase=True),
        c("phrase-projector", "phrase", "Exact phrase", text="second floor meeting room has no projector", phrase=True),
        c("phrase-reset-link", "phrase", "Exact phrase", text="password reset link expires after fifteen minutes", phrase=True),
        c("phrase-portatil", "phrase", "Frase exacta", text="no hace falta traer el portátil", phrase=True),
        c("phrase-shift", "phrase", "Exact phrase", text="thank you for covering my shift on Saturday", phrase=True),
        # keywords
        c("keywords-forklift", "keywords", "Keywords", text="forklift certification"),
        c("keywords-sourdough", "keywords", "Keywords", text="sourdough starter"),
        c("keywords-regression", "keywords", "Keywords", text="kestrel latency regression"),
        c("keywords-visa", "keywords", "Keywords", text="visa appointment consulate"),
        c("keywords-cocina", "keywords", "Palabras clave", text="presupuesto reforma cocina"),
        c("keywords-caldera", "keywords", "Palabras clave, sin tilde", text="revision caldera"),
        c("keywords-premium", "keywords", "Keywords", text="tidewater policy renewal premium"),
        c("keywords-dentist", "keywords", "Keywords", text="reschedule dentist"),
        c("keywords-inventory", "keywords", "Keywords", text="warehouse inventory count discrepancy"),
        c("keywords-marathon", "keywords", "Keywords", text="marathon training plan"),
        c("keywords-escrow", "keywords", "Keywords", text="bluefin escrow agreement"),
        # state
        c("state-unread-sender", "state", "Unread mail from hmatsuda@kumo-cloud.example.test", sender=P["hiro"][1], unread=True),
        c("state-unread-keywords", "state", "Unread mail mentioning: penalty clause", text="penalty clause", unread=True),
        c("state-unread-subject", "state", "Unread mail with 'remittance advice' in the subject", subject="remittance advice", unread=True),
        c("state-unread-spanish", "state", "Correo sin leer de iroca@gestoria-roca.example.test", sender=P["isabel"][1], unread=True),
        c("state-flagged-sender", "state", "Starred mail from sofia@marin-arquitectura.example.test", sender=P["sofia"][1], flagged=True),
        c("state-flagged-keywords", "state", "Starred mail mentioning: boarding pass", text="boarding pass", flagged=True),
        c("state-flagged-subject", "state", "Starred mail with 'action required' in the subject", subject="action required", flagged=True),
        c("state-flagged-dates", "state", "Starred mail dated 6 to 12 April 2026", flagged=True, after="2026-04-06", before="2026-04-12"),
        c("state-folder-keywords", "state", "In the work Projects folder: quillon handover", text="quillon handover", account=work, folder="Projects"),
        c("state-folder-sender", "state", "In the work Archives folder: mail from dvolkov@baltic-freight.example.test",
          sender=P["dmitri"][1], account=work, folder="Archives"),
        c("state-folder-keyword", "state", "In the home Receipts folder: warranty", text="warranty", account=home, folder="Receipts"),
        c("state-folder-subject", "state", "In the home Travel folder: subject contains itinerary", subject="itinerary", account=home, folder="Travel"),
        # attachment file names
        c("attname-lease", "attachment_name", "Attachment named lease-agreement-2026.pdf", attachment_name="lease-agreement-2026.pdf"),
        c("attname-headcount", "attachment_name", "Attachment named Q4_headcount_plan.xlsx", attachment_name="Q4_headcount_plan.xlsx"),
        c("attname-checklist", "attachment_name", "Attachment named 'Site visit checklist.docx'", attachment_name="Site visit checklist.docx"),
        c("attname-floorplan", "attachment_name", "Attachments with 'floorplan' in the name", attachment_name="floorplan"),
        c("attname-payslip", "attachment_name", "Attachments with 'payslip' in the name", attachment_name="payslip"),
        c("attname-reconciliation", "attachment_name", "Attachment with 'reconciliation' in the name", attachment_name="reconciliation"),
        c("attname-factura", "attachment_name", "Adjunto llamado factura-gestoria-0457.pdf", attachment_name="factura-gestoria-0457.pdf"),
        c("attname-nda-case", "attachment_name", "Attachment name containing nda_castellan_signed (lower case)", attachment_name="nda_castellan_signed"),
        c("attname-ferry", "attachment_name", "Attachment named ferry-ticket-0613.pdf", attachment_name="ferry-ticket-0613.pdf"),
        c("attname-sensor", "attachment_name", "Attachment named sensor-export-week32.csv", attachment_name="sensor-export-week32.csv"),
        # words only inside attachments
        c("atttext-pdf-indemnification", "attachment_text", "Words inside a PDF", text="indemnification cap", in_attachment=True),
        c("atttext-pdf-thermostat", "attachment_text", "Words inside a PDF", text="thermostat TR-4410", in_attachment=True),
        c("atttext-pdf-penalizacion", "attachment_text", "Palabras dentro de un PDF", text="penalización demora", in_attachment=True),
        c("atttext-pdf-evacuation", "attachment_text", "Words inside a PDF", text="evacuation assembly point", in_attachment=True),
        c("atttext-docx-probation", "attachment_text", "Words inside a DOCX", text="probation period", in_attachment=True),
        c("atttext-docx-honorarium", "attachment_text", "Words inside a DOCX", text="keynote speaker honorarium", in_attachment=True),
        c("atttext-docx-asamblea", "attachment_text", "Palabras dentro de un DOCX", text="asamblea vecinos", in_attachment=True),
        c("atttext-docx-rollback", "attachment_text", "Words inside a DOCX", text="rollback procedure checksum", in_attachment=True),
        c("atttext-xlsx-glasswing", "attachment_text", "Words inside an XLSX", text="glasswing retrofit", in_attachment=True),
        c("atttext-xlsx-palletjack", "attachment_text", "Words inside an XLSX", text="pallet jack", in_attachment=True),
        c("atttext-xlsx-dietas", "attachment_text", "Palabras dentro de un XLSX", text="dietas kilometraje", in_attachment=True),
        c("atttext-xlsx-sku", "attachment_text", "A product code inside an XLSX", text="SKU-88213", in_attachment=True),
        # paraphrase
        c("para-lift", "paraphrase", "Describes one message", text="when are they fixing the broken elevator", expect=["n-para-lift"]),
        c("para-boiler", "paraphrase", "Describes one message", text="who has to be in the flat for the heating repair visit", expect=["n-para-boiler"]),
        c("para-office-days", "paraphrase", "Describes one message", text="which days do we have to come into the office", expect=["n-para-office-days"]),
        c("para-card", "paraphrase", "Describes one message", text="double billing for accommodation on the corporate card", expect=["n-para-card"]),
        c("para-leaving", "paraphrase", "Describes one message", text="colleague announcing their resignation", expect=["n-para-leaving"]),
        c("para-kids", "paraphrase", "Describes one message", text="someone asking me to collect the children after their lesson", expect=["n-para-kids"]),
        c("para-prices", "paraphrase", "Describes one message", text="vendor is increasing what they charge next year", expect=["n-para-prices"]),
        c("para-laptop", "paraphrase", "Describes one message", text="damaged computer needs a temporary replacement", expect=["n-para-laptop"]),
        c("para-school", "paraphrase", "Describes one message", text="permission slip for the school outing", expect=["n-para-school"]),
        c("para-renta", "paraphrase", "Describe un mensaje", text="cuánto dinero me va a devolver Hacienda", expect=["n-para-renta"]),
        c("para-fiebre", "paraphrase", "Describe un mensaje", text="compañera que teletrabaja porque su niña está enferma", expect=["n-para-fiebre"]),
        c("para-subida", "paraphrase", "Describe un mensaje", text="el casero aumenta el alquiler", expect=["n-para-subida"]),
        # typos: 'corrected' is what the user meant; 'text' is what they typed
        c("typo-scaffolding", "typo", "One letter dropped", text="scafolding inspection", corrected="scaffolding inspection"),
        c("typo-anniversary", "typo", "One letter dropped", text="aniversary dinner", corrected="anniversary dinner"),
        c("typo-prescription", "typo", "Two letters swapped", text="perscription refill", corrected="prescription refill"),
        c("typo-glacier", "typo", "Two letters swapped", text="glaceir hiking permit", corrected="glacier hiking permit"),
        c("typo-fisioterapia", "typo", "Una letra omitida", text="fisoterapia rodilla", corrected="fisioterapia rodilla"),
        c("typo-mortgage", "typo", "One letter dropped", text="morgage valuation", corrected="mortgage valuation"),
        c("typo-wheelchair", "typo", "Two letters swapped", text="wheelchiar access", corrected="wheelchair access"),
        c("typo-quarantine", "typo", "One letter replaced", text="quarentine mailbox", corrected="quarantine mailbox"),
        c("typo-ayuntamiento", "typo", "Dos letras intercambiadas", text="ayuntameinto licencia obras", corrected="ayuntamiento licencia obras"),
        c("typo-retrospective", "typo", "Two letters swapped", text="halcyon retrospecitve", corrected="halcyon retrospective"),
        # negative
        c("neg-nonsense", "negative", "A string that occurs nowhere", text="zxqvlorptk"),
        c("neg-absent-words", "negative", "Ordinary words that occur nowhere", text="helicopter charter"),
        c("neg-absent-spanish", "negative", "Palabras que no aparecen", text="pasaporte caducado"),
        c("neg-partial-workshop", "negative", "One word is common, the other occurs nowhere", text="beekeeping workshop"),
        c("neg-partial-minutes", "negative", "A question about something that is not in the mailbox",
          text="minutes of the shareholders assembly in Geneva"),
        c("neg-sender", "negative", "Mail from an address that never wrote", sender="oliver.grant@nowhere.example.test"),
        c("neg-sender-dates", "negative", "Mail from victor@northwind-logistics.example.test in January 2025",
          sender=P["victor"][1], after="2025-01-01", before="2025-01-31"),
        c("neg-attachment-name", "negative", "Attachment named passport-scan.pdf", attachment_name="passport-scan.pdf"),
        c("neg-message-id", "negative", "A Message-ID that does not exist", message_id=f"<does-not-exist-0001@{MID_DOMAIN}>"),
        c("neg-folder", "negative", "In the work Finance folder: warranty", text="warranty", account="work", folder="Finance"),
    ]


def dev_specs() -> list[dict]:
    """Calibration queries: the same mailbox and rule as specs(), with other words.

    Search thresholds are tuned on these so the published queries stay a test set.
    The mailbox cannot grow (the published add-on run is tied to its bytes), so the
    targets are background messages and hand-written messages that no published
    query expects, except where a group of look-alike messages is shared.
    """
    c = _spec
    work, home = "work", "home"
    return [
        # header
        c("dev-header-sender-dates", "header", "Mail from lena.fischer@altamira-systems.example.test in September 2026",
          sender=P["lena"][1], after="2026-09-01", before="2026-09-30"),
        c("dev-header-sender-name", "header", "Mail from Kofi Mensah in October 2025",
          sender="Kofi Mensah", after="2025-10-01", before="2025-10-31"),
        c("dev-header-recipient-dates", "header", "Mail sent to msoler@iberdata.example.test in the first half of 2026",
          recipient=P["msoler"][1], after="2026-01-01", before="2026-06-30"),
        c("dev-header-subject-hotel", "header", "Subject contains: hotel rotterdam", subject="hotel rotterdam"),
        c("dev-header-subject-stock", "header", "Subject contains: stock system", subject="stock system"),
        c("dev-header-subject-spanish", "header", "Asunto: calendario saffron", subject="calendario saffron"),
        c("dev-header-subject-dates", "header", "Subject 'purchase order approval' in May 2026",
          subject="purchase order approval", after="2026-05-01", before="2026-05-31"),
        c("dev-header-sender-subject", "header", "Mail from noreply@ciwatch.example.test with 'failed' in the subject",
          sender=WORK_ROBOTS[0][1], subject="failed"),
        c("dev-header-message-id", "header", "The message with a given Message-ID", message_id=f"<bg-work-inbox-0100@{MID_DOMAIN}>"),
        # phrase
        c("dev-phrase-key", "phrase", "Exact phrase", text="I left the key", phrase=True),
        c("dev-phrase-mistake", "phrase", "Exact phrase", text="by mistake the invoice was", phrase=True),
        c("dev-phrase-open-items", "phrase", "Exact phrase", text="the two open items", phrase=True),
        c("dev-phrase-handover", "phrase", "Exact phrase", text="the first Quillon handover", phrase=True),
        c("dev-phrase-entrega", "phrase", "Frase exacta", text="se hace la entrega al cliente", phrase=True),
        c("dev-phrase-hotel", "phrase", "Exact phrase with several answers",
          text="The hotel in Lisbon confirmed a late arrival for Monday", phrase=True),
        # keywords
        c("dev-keywords-tracking", "keywords", "Keywords", text="tracking portal consignment"),
        c("dev-keywords-quota", "keywords", "Keywords", text="storage quota"),
        c("dev-keywords-cover", "keywords", "Keywords", text="policy schedule cover levels"),
        c("dev-keywords-region", "keywords", "Keywords", text="buckets region downtime"),
        c("dev-keywords-entries", "keywords", "Keywords with several answers", text="late entries monthly billing"),
        c("dev-keywords-planos", "keywords", "Palabras clave", text="planos planta baja"),
        c("dev-keywords-agua", "keywords", "Palabras clave", text="agua caliente tercero"),
        # state
        c("dev-state-unread-sender", "state", "Unread mail from chloe.bernard@atelier-nord.example.test",
          sender=P["chloe"][1], unread=True),
        c("dev-state-flagged-sender", "state", "Starred mail from palves@lusotech.example.test", sender=P["palves"][1], flagged=True),
        c("dev-state-folder-keywords", "state", "In the work Projects folder: ethics board orchard",
          text="ethics board orchard", account=work, folder="Projects"),
        c("dev-state-folder-sender", "state", "In the work Archives folder: mail from kofi@harbourline.example.test",
          sender=P["kofi"][1], account=work, folder="Archives"),
        # attachment file names
        c("dev-attname-headcount", "attachment_name", "Attachment named Q3_headcount_plan.xlsx", attachment_name="Q3_headcount_plan.xlsx"),
        c("dev-attname-lease", "attachment_name", "Attachment with 'lease-agreement-2025' in the name", attachment_name="lease-agreement-2025"),
        c("dev-attname-sensor", "attachment_name", "Attachment named sensor-export-week31.csv", attachment_name="sensor-export-week31.csv"),
        c("dev-attname-budget", "attachment_name", "Attachments with 'budget-tamarind' in the name", attachment_name="budget-tamarind"),
        c("dev-attname-agenda", "attachment_name", "Attachments named agenda-568.docx", attachment_name="agenda-568.docx"),
        # words only inside attachments
        c("dev-atttext-pdf-tenancy", "attachment_text", "Words inside a PDF", text="tenancy previous calendar year", in_attachment=True),
        c("dev-atttext-pdf-asesoria", "attachment_text", "Palabras dentro de un PDF", text="asesoría fiscal segundo trimestre", in_attachment=True),
        c("dev-atttext-pdf-audit", "attachment_text", "Words inside a PDF", text="audit sample INV-3742", in_attachment=True),
        c("dev-atttext-docx-credit", "attachment_text", "Words inside a DOCX", text="credit note INV-7283", in_attachment=True),
        c("dev-atttext-xlsx-receipt", "attachment_text", "Words inside an XLSX", text="receipt number A64286", in_attachment=True),
        # paraphrase
        c("dev-para-strike", "paraphrase", "Describes one message", text="dock workers walkout pushing back the ship departure",
          expect=["n-dmitri-2"]),
        c("dev-para-monitor", "paraphrase", "Describes one message", text="screen is no longer covered so fixing it costs us money",
          expect=["n-warranty-4"]),
        c("dev-para-crown", "paraphrase", "Describes one message", text="dad needs dental work over two appointments",
          expect=["n-kw-dentist-foil"]),
        c("dev-para-exits", "paraphrase", "Describes one message", text="emergency doors were obstructed during the inspection",
          expect=["n-walkthrough-foil"]),
        c("dev-para-horario", "paraphrase", "Describe un mensaje", text="horario de verano de la gestoría", expect=["n-isabel-2"]),
        c("dev-para-papeles", "paraphrase", "Describe un mensaje", text="qué documentación exige el propietario para prolongar el arrendamiento",
          expect=["n-padron-foil"]),
        # typos: the first three misspell a word that occurs in three or more messages
        c("dev-typo-breakdown", "typo", "Two letters swapped", text="payment released breakdwon", corrected="payment released breakdown"),
        c("dev-typo-evening", "typo", "Two letters swapped", text="check-in free evenign", corrected="check-in free evening"),
        c("dev-typo-trimestre", "typo", "Dos letras intercambiadas", text="factura servicios trimetsre", corrected="factura servicios trimestre"),
        c("dev-typo-surcharge", "typo", "Two letters swapped", text="fuel surchrage", corrected="fuel surcharge"),
        c("dev-typo-auditors", "typo", "Two letters swapped", text="auditros evidence folders", corrected="auditors evidence folders"),
        c("dev-typo-outage", "typo", "Two letters swapped", text="outgae report", corrected="outage report"),
        # negative
        c("dev-neg-nonsense", "negative", "A string that occurs nowhere", text="qwjkzvbnmp"),
        c("dev-neg-absent-words", "negative", "Ordinary words that occur nowhere", text="trombone rehearsal"),
        c("dev-neg-absent-spanish", "negative", "Palabras que no aparecen", text="paracaídas alquilado"),
        c("dev-neg-partial-common", "negative", "One word is common, the other occurs nowhere", text="gym membership"),
        c("dev-neg-partial-rare", "negative", "One word is rare, the other occurs nowhere", text="ledger fraud"),
        c("dev-neg-question", "negative", "A question about something that is not in the mailbox",
          text="where did we park the caravan during the film festival in Reykjavik"),
        c("dev-neg-phrase-apart", "negative", "A phrase whose words occur in one message, but apart",
          text="window seat on the way out", phrase=True),
        c("dev-neg-subject-body-only", "negative", "Subject words that occur only in a body", subject="fire exits"),
        c("dev-neg-sender", "negative", "Mail from an address that never wrote", sender="harriet.lowe@elsewhere.example.test"),
        c("dev-neg-attachment-name", "negative", "Attachment named boarding-pass.pdf", attachment_name="boarding-pass.pdf"),
        c("dev-neg-folder", "negative", "In the work Finance folder: plumber", text="plumber", account=work, folder="Finance"),
    ]


def _all_in(needed, text: str) -> bool:
    return set(needed) <= set(words(text))


def relevant(spec: dict, mail: Mail, *, quotes: bool = False) -> bool:
    """The expected-answer rule. quotes=True also counts quoted reply text (used only to check labels)."""
    if "message_id" in spec:
        return mail.message_id == spec["message_id"]
    if "expect" in spec:
        return mail.key in spec["expect"]
    body = mail.body if quotes else unquoted(mail.body)
    day = mail.date.strftime("%Y-%m-%d")
    text = spec.get("corrected") or spec.get("text")
    checks = [
        "sender" not in spec or fold(spec["sender"]) in fold(_address(mail.sender)),
        "recipient" not in spec or fold(spec["recipient"]) in fold(", ".join(_address(p) for p in mail.to)),
        "subject" not in spec or _all_in(words(spec["subject"]), mail.subject),
        "after" not in spec or day >= spec["after"],
        "before" not in spec or day <= spec["before"],
        "account" not in spec or mail.account == spec["account"],
        "folder" not in spec or mail.folder == spec["folder"],
        "unread" not in spec or mail.read != spec["unread"],
        "flagged" not in spec or mail.flagged == spec["flagged"],
        "attachment_name" not in spec or any(fold(spec["attachment_name"]) in fold(name) for name, _ in mail.attachments),
    ]
    if text and spec.get("in_attachment"):
        checks.append(any(_all_in(words(text), content) for _, content in mail.attachments))
    elif text and spec.get("phrase"):
        checks.append(f" {' '.join(words(text))} " in f" {' '.join(words(body))} ")
    elif text:
        checks.append(_all_in(words(text), mail.subject + "\n" + body))
    return all(checks)


_QUESTION_WORDS = set("a an and are as at be do for has have i in into is it me my of on the their they to we what when "
                      "which who with el la los las de del que su me va porque esta está".split())


def cases(mails: list[Mail] | None = None, *, dev: bool = False) -> list[dict]:
    """Specs with their expected Message-IDs, after checking that the labels are unambiguous.

    dev=True labels the calibration queries instead of the published ones.
    """
    mails = corpus() if mails is None else mails
    ids = [mail.message_id for mail in mails]
    if len(set(ids)) != len(ids):
        raise ValueError("Duplicate Message-ID in the corpus")
    vocabulary = set()
    for mail in mails:
        vocabulary.update(words(mail.subject + " " + mail.body))
    out = []
    for spec in (dev_specs() if dev else specs()):
        expected = [mail for mail in mails if relevant(spec, mail)]
        name = spec["id"]
        if spec["category"] == "negative":
            if expected:
                raise ValueError(f"{name}: a negative case has relevant messages")
        elif not 1 <= len(expected) <= K:
            raise ValueError(f"{name}: {len(expected)} relevant messages, expected 1..{K}")
        if {m.key for m in expected} != {m.key for m in mails if relevant(spec, m, quotes=True)}:
            raise ValueError(f"{name}: the answer depends on whether quoted replies count")
        text = spec.get("corrected") or spec.get("text") or ""
        if spec["category"] in {"keywords", "typo"}:
            # No near miss may differ from an answer only by a word ending.
            stems = [w[:max(4, len(w) - 3)] for w in words(text)]
            loose = {m.key for m in mails if all(any(t.startswith(s) for t in words(m.subject + " " + unquoted(m.body))) for s in stems)}
            if loose != {m.key for m in expected}:
                raise ValueError(f"{name}: the answer depends on word endings: {sorted(loose ^ {m.key for m in expected})}")
        if spec["category"] == "typo":
            wrong = set(words(spec["text"])) - set(words(spec["corrected"]))
            if len(wrong) != 1 or wrong & vocabulary:
                raise ValueError(f"{name}: the misspelt word must be one word that occurs nowhere")
        if spec["category"] == "attachment_text":
            if any(_all_in(words(text), m.subject + " " + m.body + " " + " ".join(n for n, _ in m.attachments)) for m in mails):
                raise ValueError(f"{name}: the words also occur outside an attachment")
        if spec["category"] == "paraphrase":
            content = [w for w in words(text) if w not in _QUESTION_WORDS]
            if any(_all_in(content, m.subject + " " + m.body) for m in expected):
                raise ValueError(f"{name}: the described message contains every query word")
        out.append({**spec, "expected": sorted(m.message_id for m in expected)})
    counts = {category: sum(case["category"] == category for case in out) for category in CATEGORIES}
    minimum = 4 if dev else 10
    if min(counts.values()) < minimum:
        raise ValueError(f"Every category needs at least {minimum} cases: {counts}")
    return out


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="New directory to write profile/ and queries.json into")
    args = parser.parse_args(argv)
    args.directory.mkdir(mode=0o700, parents=True, exist_ok=False)
    print(json.dumps(write_corpus(args.directory), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
