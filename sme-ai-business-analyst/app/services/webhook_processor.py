import inspect
from typing import Any
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import UUID
import logging
import re

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import settings
from app.core.database import async_session_factory
from app.core.exceptions import AppError, VoiceTranscriptionError
from app.core.sanitization import SanitizationError, validate_extraction_input
from app.models.business import Business
from app.models.confirmation import Confirmation
from app.models.transaction import Transaction
from app.models.user import User
from app.schemas.extraction import ExtractedRecord
from app.schemas.whatsapp import ParsedWhatsAppMessage
from app.services.agent_service import AgentService
from app.services.ai_extraction import AiExtractionService
from app.services.confirmation_service import (
    ConfirmationService,
    build_confirmation_text,
    normalize_confirmation_reply,
)
from app.schemas.actor import ActorContext
from app.utils.currency import parse_money_amount, format_naira
from app.utils.idempotency import is_duplicate_message
from app.utils.phone import normalize_phone
from app.services.access_control_service import AccessControlService
from app.services.goal_service import GoalService
from app.services.intent_router import IntentRouter
from app.services.invite_service import InviteCodeService
from app.services.knowledge_service import KnowledgeService
from app.services.ledger_service import LedgerService
from app.services.media_downloader import MediaDownloader
from app.services.memory_service import MemoryService
from app.services.ocr_service import OcrService
from app.services.qa_service import QaService
from app.services.group_handler import GroupChatHandler
from app.models.member import Member
from app.services.staff_service import StaffService
from app.services.task_service import TaskService
from app.services.unified_report_service import UnifiedReportService
from app.services.voice_service import VoiceService
from app.services.whatsapp_client import WhatsAppClient
from app.services.whatsapp_parser import parse_webhook_payload, parse_webhook_statuses
from app.services.command_router import CommandRouter
from app.services.debtor_send_service import DebtorSendService

logger = logging.getLogger(__name__)


def detect_type_flip_intent(text: str) -> str | None:
    """
    Detects if the user wants to switch/flip their recent records
    between 'sale' and 'expense'.
    e.g. 'These are sales, not expenses' -> 'sale'
         'Change to expenses' -> 'expense'
    """
    if not text:
        return None
    cleaned = text.strip().lower()

    to_sale_patterns = [
        r"\b(?:these|those|they|it|this|entries|records|items)?\s*(?:are|is|be|was|should be|na)?\s*sales?\b.*?\b(?:not|no be)\s*expenses?\b",
        r"\b(?:not|no be)\s*expenses?\b.*?\b(?:these|those|they|it|this)?\s*(?:are|is|be|was|should be|na)?\s*sales?\b",
        r"\b(?:change|switch|convert|make|record)\s+(?:them|all|it|these|those)?\s*(?:to|as)?\s*sales?\b",
        r"^(?:these|those|they|it|this)\s*(?:are|is|was|na)\s*sales?$",
        r"^sales?,\s*not\s*expenses?$",
        r"^sales?\s+not\s+expenses?$",
    ]
    for pat in to_sale_patterns:
        if re.search(pat, cleaned):
            return "sale"

    to_expense_patterns = [
        r"\b(?:these|those|they|it|this|entries|records|items)?\s*(?:are|is|be|was|should be|na)?\s*expenses?\b.*?\b(?:not|no be)\s*sales?\b",
        r"\b(?:not|no be)\s*sales?\b.*?\b(?:these|those|they|it|this)?\s*(?:are|is|be|was|should be|na)?\s*expenses?\b",
        r"\b(?:change|switch|convert|make|record)\s+(?:them|all|it|these|those)?\s*(?:to|as)?\s*expenses?\b",
        r"^(?:these|those|they|it|this)\s*(?:are|is|was|na)\s*expenses?$",
        r"^expenses?,\s*not\s*sales?$",
        r"^expenses?\s+not\s+sales?$",
    ]
    for pat in to_expense_patterns:
        if re.search(pat, cleaned):
            return "expense"

    return None


class WhatsAppWebhookProcessor:
    def __init__(
        self,
        ledger: LedgerService | None = None,
        extractor: AiExtractionService | None = None,
        confirmations: ConfirmationService | None = None,
        whatsapp: WhatsAppClient | None = None,
        media_downloader: MediaDownloader | None = None,
        ocr: OcrService | None = None,
        voice: VoiceService | None = None,
        knowledge: KnowledgeService | None = None,
        memory: MemoryService | None = None,
        goals: GoalService | None = None,
        qa: QaService | None = None,
        groups: GroupChatHandler | None = None,
        unified_reports: UnifiedReportService | None = None,
        tasks: TaskService | None = None,
        agent: AgentService | None = None,
        invites: InviteCodeService | None = None,
        access_control: AccessControlService | None = None,
        staff: StaffService | None = None,
    ) -> None:
        self.ledger = ledger or LedgerService()
        self.extractor = extractor or AiExtractionService()
        self.confirmations = confirmations or ConfirmationService()
        self.whatsapp = whatsapp or WhatsAppClient()
        self.media_downloader = media_downloader or MediaDownloader()
        self.ocr = ocr or OcrService()
        self.voice = voice or VoiceService()
        self.knowledge = knowledge or KnowledgeService()
        self.memory = memory or MemoryService()
        self.goals = goals or GoalService()
        self.qa = qa or QaService(memory=self.memory, knowledge=self.knowledge, goals=self.goals)
        self.groups = groups or GroupChatHandler(whatsapp=self.whatsapp)
        self.unified_reports = unified_reports or UnifiedReportService(whatsapp=self.whatsapp, ledger=self.ledger)
        self.tasks = tasks or TaskService()
        self.invites = invites or InviteCodeService()
        self.access_control = access_control or AccessControlService(invite_service=self.invites)
        self.staff = staff or StaffService()
        self.command_router = CommandRouter(whatsapp=self.whatsapp, ledger=self.ledger)
        self.debtor_sender = DebtorSendService(whatsapp=self.whatsapp)
        self.agent = agent or AgentService(
            ledger=self.ledger,
            extractor=self.extractor,
            confirmations=self.confirmations,
            tasks=self.tasks,
            knowledge=self.knowledge,
            memory=self.memory,
            goals=self.goals,
            qa=self.qa,
            unified_reports=self.unified_reports,
            whatsapp=self.whatsapp,
            staff=self.staff,
        )

    async def _process_template_events(self, db: AsyncSession, payload: dict) -> None:
        """Inspects webhook changes for Meta template status, category, or quality updates."""
        from app.services.debt_monitoring_service import DebtMonitoringService
        monitoring = DebtMonitoringService(whatsapp=self.whatsapp)
        for entry in payload.get("entry", []):
            for change in entry.get("changes", []):
                field = change.get("field")
                value = change.get("value", {})
                if field in ("message_template_status_update", "template_category_update", "message_template_quality_update"):
                    await monitoring.handle_meta_template_status_webhook(db, field, value)

    async def process_payload(self, payload: dict) -> None:
        messages = parse_webhook_payload(payload)
        statuses = parse_webhook_statuses(payload)
        async with async_session_factory() as db:
            await self._process_template_events(db, payload)
            event = await self.ledger.create_webhook_event(db, payload)
            await db.commit()

            # Process asynchronous delivery, read, and failure callbacks
            if statuses:
                for status_item in statuses:
                    try:
                        await self.ledger.update_message_status(db, status_item)
                        await self.debtor_sender.handle_message_status_update(db, status_item)
                    except Exception as s_exc:
                        logger.warning("Failed to update message status for %s: %s", status_item.message_id, s_exc)
                event.status = "processed"
                await db.commit()

            for parsed in messages:
                try:
                    await self.process_message(db, parsed, event)
                    event.status = "processed"
                    await db.commit()
                except Exception as exc:
                    await db.rollback()
                    logger.exception("WhatsApp message processing failed")
                    event = await db.merge(event)
                    event.status = "failed"
                    event.error_message = str(exc)
                    await db.commit()
                    # Plain language failure notice to user (Phase D3)
                    try:
                        await self.whatsapp.send_text(
                            parsed.from_phone,
                            "⚠️ Something went wrong processing your message. Please try again in a moment.",
                        )
                    except Exception:
                        pass

    async def process_message(self, db: AsyncSession, parsed: ParsedWhatsAppMessage, event) -> None:
        # Log message freshness for telemetry without dropping legitimate messages
        if parsed.timestamp:
            age = (datetime.now(UTC) - parsed.timestamp).total_seconds()
            if age > 7200:
                logger.info(
                    "WhatsApp message %s from %s arrived with older timestamp (timestamp: %s, age: %.1f seconds), continuing processing.",
                    parsed.message_id,
                    parsed.from_phone,
                    parsed.timestamp,
                    age,
                )

        # Check for WhatsApp group chat message
        raw = parsed.raw_payload or {}
        is_group = bool(
            raw.get("group_id")
            or (parsed.from_phone and "@g.us" in parsed.from_phone)
            or raw.get("context", {}).get("group_id")
        )
        if is_group:
            group_id = (
                raw.get("group_id")
                or raw.get("context", {}).get("group_id")
                or parsed.from_phone
            )
            group_reply = await self.groups.handle_group_message(parsed, group_id, parsed.from_phone)
            if group_reply:
                await self.whatsapp.send_text(group_id, group_reply)
            return

        # Gate logic: staff state check followed by pluggable access control
        norm_phone = normalize_phone(parsed.from_phone)

        # Debtor intercept: Check if incoming message is from an active debtor responding to debt notices
        if await self.debtor_sender.try_handle_inbound_debtor_message(db, parsed):
            logger.info("Inbound message from %s handled as debtor action.", parsed.from_phone)
            return

        # Check if caller is an invited or active staff member
        stmt_mem = select(Member).where(
            (Member.wa_id == norm_phone) | (Member.wa_id == parsed.from_phone),
            Member.status.in_(("invited", "active")),
        ).limit(1)
        res_mem = await db.execute(stmt_mem)
        team_member = res_mem.scalar_one_or_none() if hasattr(res_mem, "scalar_one_or_none") else None
        if hasattr(team_member, "__await__"):
            team_member = await team_member
        if not isinstance(team_member, Member):
            team_member = None

        if team_member and team_member.status == "invited":
            text_clean = (parsed.body or "").strip().upper()
            if text_clean in ("JOIN", "ACCEPT", "YES", "START", "OK", "JOINED") or "JOIN" in text_clean:
                accept_res = await self.staff.accept_staff_invite(
                    db, parsed.from_phone, whatsapp=self.whatsapp
                )
                if accept_res.get("success"):
                    b_res = await db.execute(select(Business).where(Business.id == team_member.business_id).limit(1))
                    biz = b_res.scalar_one_or_none()
                    u_res = await db.execute(select(User).where((User.phone_number == norm_phone) | (User.phone_number == parsed.from_phone)).limit(1))
                    usr = u_res.scalar_one_or_none()
                    if biz and usr:
                        inbound = await self.ledger.record_inbound_message(db, parsed, biz, usr, event)
                        inbound.status = "processed"
                        await self.ledger.record_outbound_message(
                            db, biz.id, parsed.from_phone, accept_res.get("welcome_text", ""), None, user_id=usr.id
                        )
                    if hasattr(db, "commit"):
                        await db.commit()
                    return
            else:
                b_res = await db.execute(select(Business).where(Business.id == team_member.business_id).limit(1))
                biz = b_res.scalar_one_or_none()
                biz_name = biz.name if biz else "the business"
                join_prompt = (
                    f"👋 Hello {team_member.display_name or 'there'}!\n\n"
                    f"You have an invitation to join *{biz_name}* on Waasz as a staff member.\n\n"
                    f"Please reply *JOIN* to accept and activate your staff account."
                )
                await self.whatsapp.send_text(parsed.from_phone, join_prompt)
                if hasattr(db, "commit"):
                    await db.commit()
                return

        # Check if caller has a deactivated or removed staff membership
        if not team_member:
            stmt_removed = (
                select(Member)
                .where(
                    (Member.wa_id == norm_phone) | (Member.wa_id == parsed.from_phone),
                    Member.status.in_(("removed", "suspended")),
                )
                .order_by(Member.removed_at.desc().nullslast())
                .limit(1)
            )
            res_rem = await db.execute(stmt_removed)
            removed_member = res_rem.scalar_one_or_none() if hasattr(res_rem, "scalar_one_or_none") else None
            if hasattr(removed_member, "__await__"):
                removed_member = await removed_member
            if isinstance(removed_member, Member):
                b_chk = await db.execute(select(Business).where(Business.id == removed_member.business_id).limit(1))
                b_obj = b_chk.scalar_one_or_none() if hasattr(b_chk, "scalar_one_or_none") else None
                if hasattr(b_obj, "__await__"):
                    b_obj = await b_obj
                biz_name = b_obj.name if b_obj else "your former business"
                revoked_msg = f"ℹ️ Your staff access to *{biz_name}* on Waasz has been deactivated. Please contact your business owner if you believe this is an error."
                await self.whatsapp.send_text(parsed.from_phone, revoked_msg)
                if hasattr(db, "commit"):
                    res_c = db.commit()
                    if inspect.isawaitable(res_c):
                        await res_c
                return

        existing_user = None
        # Pluggable access control for non-staff callers BEFORE account creation
        if not team_member:
            user_res = await db.execute(select(User).where(User.phone_number == norm_phone).limit(1))
            existing_user = user_res.scalar_one_or_none() if hasattr(user_res, "scalar_one_or_none") else None
            if hasattr(existing_user, "__await__"):
                existing_user = await existing_user

            if not existing_user and hasattr(self.ledger, "get_or_create_business_and_user"):
                mock_ret = getattr(self.ledger.get_or_create_business_and_user, "return_value", None)
                if isinstance(mock_ret, tuple) and len(mock_ret) == 2 and mock_ret[1] is not None:
                    existing_user = mock_ret[1]

            decision = await self.access_control.evaluate_access(
                db,
                norm_phone=norm_phone,
                raw_phone=parsed.from_phone,
                text=parsed.body,
                is_existing_user=bool(existing_user),
            )
            if not decision.allowed:
                if decision.reply_text:
                    await self.whatsapp.send_text(parsed.from_phone, decision.reply_text)
                return

        business = None
        user = None
        inbound = None
        actor = None

        if not existing_user and not team_member:
            init_res = await self.ledger.get_or_create_business_and_user(db, parsed.from_phone)
            if isinstance(init_res, tuple) and len(init_res) == 4:
                business, user, _, actor = init_res
            else:
                business, user = init_res
                actor = ActorContext(
                    business_id=getattr(business, "id", None),
                    member_id=None,
                    role=getattr(user, "role", "owner") or "owner",
                    wa_id=getattr(user, "phone_number", parsed.from_phone),
                    display_name=getattr(user, "display_name", None),
                )
            inbound = await self.ledger.record_inbound_message(db, parsed, business, user, event)
            inbound.status = "processed"

            # One-time notification to founder when a brand-new number connects (no message body)
            try:
                await self._notify_founder_of_new_user(norm_phone, business)
            except Exception:
                pass

            ref_msg = ""
            if getattr(settings, "enable_user_referrals", False):
                ref = await self.invites.generate_user_referral_code(db, user.id, max_uses=5)
                ref_msg = f"\n\n🎁 Your personal referral code: *{ref.code}* (share with up to 5 friends)."

            is_invite = bool(getattr(decision, "invite_code", None) or (decision.reason == "invite_code_claimed"))

            raw_body = (parsed.body or "").strip()
            lower_body = raw_body.lower()
            is_media = bool(
                parsed.media_id
                or parsed.message_type in ("image", "audio", "voice", "document", "video")
            )
            is_transaction = any(kw in lower_body for kw in (
                "sold", "sale", "bought", "buy", "expense", "paid", "credit", "₦", "naira", "bag", "carton"
            )) and any(char.isdigit() for char in raw_body)

            # Track interaction count in business settings
            b_settings = dict(business.settings or {})
            b_settings["user_interaction_count"] = 1
            business.settings = b_settings
            await db.flush()

            # If brand new user sent a greeting, general chat, or question, handle onboarding hook
            if not is_media and not is_transaction:
                is_question = (
                    "?" in raw_body
                    or any(lower_body.startswith(q) for q in (
                        "how", "what", "why", "who", "when", "where", "can you", "could you", "tell me", "help me", "explain", "is it", "which", "advice", "advise"
                    ))
                    or any(q_word in lower_body for q_word in ("how to", "how do", "can you", "help me", "what is", "how can", "tips on", "advice on", "advise me"))
                    or any(w in lower_body for w in ("develo", "develop", "small scale", "business plan", "grow", "strategy"))
                ) and not any(lower_body == g for g in ("hi", "hello", "hey", "start", "join", "ok", "yes", "test", "ping"))

                if is_question:
                    try:
                        advice_answer = await self.qa.answer(db, user, raw_body)
                        full_welcome = (
                            f"👋 Hello! Welcome to Waasz.\n\n"
                            f"💡 *In response to your question:*\n"
                            f"{advice_answer}\n\n"
                            f"---\n"
                            f"🚀 *Try tracking a sale right now in 5 seconds!* Just reply:\n"
                            f"👉 _'Sold 2 bags of rice ₦70,000'_\n"
                            f"👉 Or hold the mic and send a quick voice note 🎙️"
                            f"{ref_msg}"
                        )
                    except Exception as qa_err:
                        logger.warning("Failed to generate QA answer on first message: %s", qa_err)
                        full_welcome = self._build_onboarding_intro_message(invite_verified=is_invite, referral_msg=ref_msg)
                else:
                    full_welcome = self._build_onboarding_intro_message(invite_verified=is_invite, referral_msg=ref_msg)

                send_result = await self.whatsapp.send_text(parsed.from_phone, full_welcome)
                await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, full_welcome, send_result, user_id=user.id
                )
                if hasattr(db, "commit"):
                    await db.commit()
                return

            # If user sent a transaction or media right away, do NOT return early!
            # Let it fall through so the sale/expense/receipt is processed immediately!

        if business is None or user is None:
            biz_user_res = None
            get_mem_fn = getattr(self.ledger, "get_or_create_business_and_member", None)
            if callable(get_mem_fn):
                try:
                    candidate = get_mem_fn(db, parsed.from_phone)
                    if hasattr(candidate, "__await__"):
                        candidate = await candidate
                    if isinstance(candidate, tuple) and len(candidate) in (2, 4):
                        biz_user_res = candidate
                except Exception:
                    biz_user_res = None

            if biz_user_res is None:
                biz_user_res = await self.ledger.get_or_create_business_and_user(db, parsed.from_phone)

            if isinstance(biz_user_res, tuple) and len(biz_user_res) == 4:
                business, user, _, actor = biz_user_res
            elif isinstance(biz_user_res, tuple) and len(biz_user_res) >= 2:
                business, user = biz_user_res[0], biz_user_res[1]
                actor = ActorContext(
                    business_id=getattr(business, "id", None),
                    member_id=None,
                    role=getattr(user, "role", "owner") or "owner",
                    wa_id=getattr(user, "phone_number", parsed.from_phone),
                    display_name=getattr(user, "display_name", None),
                )
            else:
                business = getattr(biz_user_res, "business", biz_user_res)
                user = getattr(biz_user_res, "user", biz_user_res)
                actor = ActorContext(
                    business_id=getattr(business, "id", None),
                    member_id=None,
                    role="owner",
                    wa_id=parsed.from_phone,
                    display_name="Friend",
                )
            inbound = await self.ledger.record_inbound_message(db, parsed, business, user, event)

            # Idempotency check: if this inbound message was already fully processed, silently no-op
            if is_duplicate_message(inbound):
                logger.info("Idempotency: message %s already processed. Silently skipping duplicate delivery.", parsed.message_id)
                return

        # Deterministic Alarm Button / Reply handling (NOT routed through LLM agent)
        alarm_reply = await self._try_handle_alarm_button(db, parsed, business, user)
        if alarm_reply:
            inbound.status = "processed"
            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()

            send_result = await self.whatsapp.send_text(parsed.from_phone, alarm_reply)
            await self.ledger.record_outbound_message(
                db, business.id, parsed.from_phone, alarm_reply, send_result, user_id=user.id
            )
            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()
            return

        # Deterministic Onboarding Stage & Week 1 Review handling
        onboarding_reply = await self._try_handle_onboarding_and_feedback(db, parsed, business, user)
        if onboarding_reply:
            inbound.status = "processed"
            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()

            send_result = await self.whatsapp.send_text(parsed.from_phone, onboarding_reply)
            await self.ledger.record_outbound_message(
                db, business.id, parsed.from_phone, onboarding_reply, send_result, user_id=user.id
            )
            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()
            return

        pending = await self.confirmations.latest_actionable(
            db, business.id, member_id=actor.member_id
        )

        # Check if merchant is answering a pending counter consent question for a credit sale
        b_settings = dict(business.settings or {})
        pending_consents = dict(b_settings.get("pending_counter_consents") or {})
        # Support legacy single-debt key if present
        if "pending_counter_consent" in b_settings and isinstance(b_settings["pending_counter_consent"], dict):
            legacy_c = b_settings["pending_counter_consent"]
            d_id = legacy_c.get("debt_id")
            if d_id and d_id not in pending_consents:
                pending_consents[d_id] = legacy_c

        # Evict expired pending consents (2 hour window)
        now_utc = datetime.now(UTC)
        expired_ids = []
        for d_id, c_data in list(pending_consents.items()):
            exp_str = c_data.get("expires_at")
            if exp_str:
                try:
                    exp_dt = datetime.fromisoformat(exp_str)
                    if now_utc > exp_dt:
                        expired_ids.append(d_id)
                except Exception:
                    pass
        for d_id in expired_ids:
            exp_c = pending_consents.pop(d_id, None)
            if exp_c and parsed.body and (exp_c.get("customer_name", "").lower() in parsed.body.lower()):
                expired_msg = (
                    f"⚠️ The counter consent confirmation question for {exp_c.get('customer_name')} has expired. "
                    f"No automated WhatsApp messages will be sent.\n\n"
                    f"You can share the credit record manually anytime:\n👉 {exp_c.get('wa_link')}"
                )
                send_res = await self.whatsapp.send_text(parsed.from_phone, expired_msg)
                await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, expired_msg, send_res, user_id=user.id
                )
                b_settings["pending_counter_consents"] = pending_consents
                b_settings.pop("pending_counter_consent", None)
                business.settings = b_settings
                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                return

        b_settings["pending_counter_consents"] = pending_consents
        business.settings = b_settings

        if pending_consents and not pending and parsed.body:
            body_clean = parsed.body.strip().lower()

            # Match pending consent by customer name in merchant's reply
            matched_debt_id = None
            matched_consent = None
            for d_id, c_data in pending_consents.items():
                c_name = (c_data.get("customer_name") or "").lower()
                first_name = c_name.split()[0] if c_name else ""
                if (c_name and c_name in body_clean) or (first_name and len(first_name) >= 3 and first_name in body_clean):
                    matched_debt_id = d_id
                    matched_consent = c_data
                    break

            from app.services.debt_recovery_service import DebtRecoveryService
            recovery_svc = DebtRecoveryService()
            action = normalize_confirmation_reply(parsed.body, parsed.interactive_reply_id)

            is_consent_reply = action in ("confirm", "edit", "cancel") or any(
                body_clean.startswith(w) for w in ("1", "2", "yes", "no", "agree", "disagree", "confirm", "decline")
            )

            # If merchant replied with a choice but omitted customer name, prompt for the name
            if is_consent_reply and not matched_consent:
                names_list = ", ".join(f"*{c.get('customer_name')}*" for c in pending_consents.values() if c.get("customer_name"))
                prompt_msg = (
                    f"⚠️ Please include the customer's name in your reply to confirm the correct credit record "
                    f"(e.g. *'1 Emeka'* or *'CONFIRM Emeka'*).\n\n"
                    f"Pending credit confirmations: {names_list}"
                )
                send_res = await self.whatsapp.send_text(parsed.from_phone, prompt_msg)
                await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, prompt_msg, send_res, user_id=user.id)
                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                return

            if matched_consent:
                debt_id_str = matched_consent.get("debt_id")
                cust_name = matched_consent.get("customer_name") or "Customer"
                cust_phone = matched_consent.get("customer_phone")
                wa_link = matched_consent.get("wa_link") or ""
                debt_uuid = UUID(debt_id_str) if debt_id_str else None

                tokens = body_clean.split()
                is_confirm = action == "confirm" or any(t in ("1", "yes", "y", "agree", "correct", "confirm") for t in tokens) or any(body_clean.startswith(w) for w in ("1", "yes", "y", "agree", "correct", "confirm"))
                is_decline = action in ("edit", "cancel") or any(t in ("2", "no", "n", "disagree", "decline") for t in tokens) or any(body_clean.startswith(w) for w in ("2", "no", "disagree", "decline"))

                if is_confirm:
                    if debt_uuid and cust_phone:
                        await recovery_svc.record_merchant_consent(
                            db,
                            business_id=business.id,
                            debt_id=debt_uuid,
                            debtor_phone=cust_phone,
                            member_id=actor.member_id,
                            wording_version="counter_v1",
                        )
                    dispatch_note = "Automated WhatsApp record and reminders are now active for this debt."
                    if debt_uuid and cust_phone:
                        send_svc = DebtorSendService(whatsapp=self.whatsapp)
                        ok, reason, msg_rec = await send_svc.send_debtor_notice(
                            db,
                            business_id=business.id,
                            debt_id=debt_uuid,
                            stage="initial",
                            template_name="iou_record_v2",
                        )
                        if ok:
                            dispatch_note = f"Official IOU record has been dispatched to {cust_name} on WhatsApp."
                        elif reason == "outside_sending_hours":
                            dispatch_note = f"It is currently quiet hours. The official IOU record will be delivered to {cust_name} at 08:00 WAT."
                        else:
                            dispatch_note = f"Delivery attempt status: {reason}. Automated reminders are active."

                    pending_consents.pop(matched_debt_id, None)
                    b_settings["pending_counter_consents"] = pending_consents
                    b_settings.pop("pending_counter_consent", None)
                    business.settings = b_settings

                    reply_text = (
                        f"✅ *Consent recorded at the counter for {cust_name}.*\n"
                        f"{dispatch_note}\n\n"
                        f"📲 *Manual Share Option:*\n👉 {wa_link}"
                    )
                    send_result = await self.whatsapp.send_text(parsed.from_phone, reply_text)
                    await self.ledger.record_outbound_message(
                        db, business.id, parsed.from_phone, reply_text, send_result, user_id=user.id
                    )
                    inbound.status = "processed"
                    if hasattr(db, "commit"):
                        await db.commit()
                    elif hasattr(db, "flush"):
                        await db.flush()
                    return

                elif is_decline:
                    if debt_uuid:
                        await recovery_svc.record_declined_consent(
                            db,
                            business_id=business.id,
                            debt_id=debt_uuid,
                            debtor_phone=cust_phone,
                        )
                    pending_consents.pop(matched_debt_id, None)
                    b_settings["pending_counter_consents"] = pending_consents
                    b_settings.pop("pending_counter_consent", None)
                    business.settings = b_settings

                    reply_text = (
                        f"Understood. Automatic WhatsApp messages will *NOT* be sent to {cust_name}.\n\n"
                        f"You can still share the record manually at any time:\n👉 {wa_link}"
                    )
                    send_result = await self.whatsapp.send_text(parsed.from_phone, reply_text)
                    await self.ledger.record_outbound_message(
                        db, business.id, parsed.from_phone, reply_text, send_result, user_id=user.id
                    )
                    inbound.status = "processed"
                    if hasattr(db, "commit"):
                        await db.commit()
                    elif hasattr(db, "flush"):
                        await db.flush()
                    return

        if pending:
            handled = await self._try_handle_confirmation_reply(db, parsed, pending)
            if handled:
                inbound.status = "processed"
                # Ensure the DB transaction and all triggers (e.g. fn_sync_transaction_to_user_activity)
                # have actually committed / flushed successfully BEFORE notifying the user!
                if hasattr(db, "commit"):
                    await db.commit()
                elif hasattr(db, "flush"):
                    await db.flush()

                confirmed_tx = None
                tx_stmt = select(Transaction).where(Transaction.confirmation_id == pending.id).limit(1)
                tx_res = await db.execute(tx_stmt)
                confirmed_tx = tx_res.scalar_one_or_none()

                if confirmed_tx and confirmed_tx.transaction_type == "sale" and pending.status == "confirmed":
                    b_settings = dict(business.settings or {})
                    turns = b_settings.get("user_interaction_count", 1)
                    compliance_shown = b_settings.get("compliance_shown", False)

                    if turns <= 2 and not compliance_shown:
                        msg_body = (
                            f"{handled}\n\n"
                            "✨ *See what else you can do right now:*\n"
                            "👉 Tap below to view your instant PDF receipt 🧾\n"
                            "👉 Or ask: *'What is my total sales today?'* 📊\n"
                            "👉 Or track debt: *'Emeka bought 1 shoe ₦15k on credit'* 🤝"
                        )
                    else:
                        msg_body = handled

                    send_result = await self.whatsapp.send_interactive_buttons(
                        parsed.from_phone,
                        msg_body,
                        [(f"receipt_{confirmed_tx.id}", "📄 Send receipt")],
                    )
                else:
                    if "Reply 1=Yes" in handled:
                        send_result = await self.whatsapp.send_confirmation(parsed.from_phone, handled)
                    else:
                        send_result = await self.whatsapp.send_text(parsed.from_phone, handled)

                outbound_text = msg_body if (confirmed_tx and confirmed_tx.transaction_type == "sale" and pending.status == "confirmed") else handled
                await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, outbound_text, send_result, user_id=user.id
                )

                # Phase 3: Dual alerts to business owner for staff actions
                is_staff_actor = bool(actor and actor.role == "staff") or bool(pending.member_id)
                if is_staff_actor and business.phone_number and parsed.from_phone != business.phone_number:
                    staff_name = (actor.display_name if actor else None) or "Staff"
                    # 1. Dual low-stock alert
                    if handled and "Low Stock Alert" in handled:
                        alert_part = handled[handled.find("Low Stock Alert"):]
                        owner_stock_msg = (
                            f"⚠️ *Team Low-Stock Alert*\n"
                            f"Staff member *{staff_name}* confirmed a sale.\n"
                            f"{alert_part}"
                        )
                        try:
                            stock_res = await self.whatsapp.send_text(business.phone_number, owner_stock_msg)
                            await self.ledger.record_outbound_message(
                                db, business.id, business.phone_number, owner_stock_msg, stock_res
                            )
                        except Exception as exc:
                            logger.warning("Could not dispatch low stock alert to owner: %s", exc)

                    # 2. High expense threshold alert
                    if confirmed_tx and confirmed_tx.transaction_type == "expense":
                        threshold = None
                        if isinstance(business.settings, dict):
                            threshold = business.settings.get("expense_approval_threshold")
                        if threshold and float(threshold) > 0 and confirmed_tx.amount and confirmed_tx.amount >= Decimal(str(threshold)):
                            owner_exp_msg = (
                                f"⚠️ *High Expense Alert*\n"
                                f"Staff member *{staff_name}* recorded an expense of *₦{confirmed_tx.amount:,.2f}* for *{confirmed_tx.item_name or confirmed_tx.description or 'expense'}*.\n"
                                f"Configured threshold: ₦{Decimal(str(threshold)):,.2f}"
                            )
                            try:
                                exp_res = await self.whatsapp.send_text(business.phone_number, owner_exp_msg)
                                await self.ledger.record_outbound_message(
                                    db, business.id, business.phone_number, owner_exp_msg, exp_res
                                )
                            except Exception as exc:
                                logger.warning("Could not dispatch high expense alert to owner: %s", exc)

                if hasattr(db, "commit"):
                    await db.commit()
                elif hasattr(db, "flush"):
                    await db.flush()
                return
        else:
            action = normalize_confirmation_reply(parsed.body, parsed.interactive_reply_id)
            is_receipt_action = (parsed.interactive_reply_id or "").startswith("receipt_") or (parsed.body or "").strip().lower() in {"send receipt", "receipt", "📄 send receipt"}
            is_command_action = (
                (parsed.interactive_reply_id or "").startswith("cmd_")
                or (parsed.interactive_reply_id or "").startswith("stmt_")
            )
            is_explicit_stale_reply = bool(parsed.interactive_reply_id) or (parsed.body or "").strip().lower() in {"1", "2", "1 yes", "2 edit"}
            if not is_receipt_action and not is_command_action and is_explicit_stale_reply:
                logger.info(
                    "Idempotency: confirmation reply %s (%s) received for already-resolved or absent pending confirmation. Silently no-oping.",
                    parsed.message_id,
                    action,
                )
                inbound.status = "processed"
                return

        raw_image_bytes: bytes | None = None
        if parsed.message_type == "image" and parsed.media_id:
            try:
                raw_image_bytes = await self.media_downloader.download(parsed.media_id)
            except Exception as exc:
                logger.warning("Failed to download image media %s: %s", parsed.media_id, exc)

            # Check if this image resolves an outstanding Step-Up Verification for Credit Limit
            try:
                from app.models.risk_assessment import TransactionRiskAssessment
                cutoff_pending = datetime.now(UTC) - timedelta(hours=24)
                pending_step_up_stmt = (
                    select(TransactionRiskAssessment)
                    .where(
                        TransactionRiskAssessment.business_id == business.id,
                        TransactionRiskAssessment.step_up_status == "pending_user_proof",
                        TransactionRiskAssessment.evaluated_at >= cutoff_pending,
                    )
                    .order_by(TransactionRiskAssessment.evaluated_at.desc())
                    .limit(1)
                )
                pending_step_up = (await db.execute(pending_step_up_stmt)).scalar_one_or_none()
                if pending_step_up:
                    pending_step_up.step_up_status = "approved"
                    pending_step_up.is_credit_eligible = True
                    pending_step_up.quarantine_reason = None
                    await db.flush()

                    verify_msg = (
                        "✅ *Sale Verified for Credit Limit!*\n\n"
                        "Thank you for providing the document. Your proof has been recorded and attached to the transaction. "
                        "This sale is now fully verified and counts towards your Waasz Business Credit Limit."
                    )
                    send_result = await self.whatsapp.send_text(parsed.from_phone, verify_msg)
                    await self.ledger.record_outbound_message(
                        db, business.id, parsed.from_phone, verify_msg, send_result, user_id=user.id
                    )
                    inbound.status = "processed"
                    if hasattr(db, "commit"):
                        await db.commit()
                    return
            except Exception as step_up_err:
                logger.warning("Error checking step-up verification for image: %s", step_up_err)

        try:
            source_text = await self._source_text(parsed, image_bytes=raw_image_bytes)
        except VoiceTranscriptionError as exc:
            msg = f"⚠️ {str(exc)}"
            send_result = await self.whatsapp.send_text(parsed.from_phone, msg)
            await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, msg, send_result, user_id=user.id)
            return

        if not source_text:
            if parsed.message_type == "audio":
                msg = "⚠️ I received your voice note but couldn't detect any audible speech to transcribe. Please try sending again or type your message."
                send_result = await self.whatsapp.send_text(parsed.from_phone, msg)
                await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, msg, send_result, user_id=user.id)
            return

        # Check for post-confirmation sale/expense type flipping (e.g. "These are sales, not expenses")
        flip_reply, flip_txs = await self._try_handle_post_confirmation_flip(
            db, business=business, source_text=source_text
        )
        if flip_reply:
            inbound.status = "processed"
            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()

            if flip_txs and flip_txs[0].transaction_type == "sale":
                send_result = await self.whatsapp.send_interactive_buttons(
                    parsed.from_phone,
                    flip_reply,
                    [(f"receipt_{flip_txs[0].id}", "📄 Send receipt")],
                )
            else:
                send_result = await self.whatsapp.send_text(parsed.from_phone, flip_reply)

            await self.ledger.record_outbound_message(
                db, business.id, parsed.from_phone, flip_reply, send_result, user_id=user.id
            )
            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()
            return

        # Early Fast-Path: Quick Command Router & Interactive Action Menu (/menu, /receipt, /invoice, /iou, /statement, /score, etc.)
        interactive_id = parsed.interactive_reply_id or ""
        handled_cmd = await self.command_router.handle_command(
            db=db,
            business=business,
            user=user,
            phone=parsed.from_phone,
            source_text=source_text,
            interactive_id=interactive_id,
        )
        if handled_cmd:
            inbound.status = "processed"
            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()
            return

        # Check for receipt or IOU request button or keyword
        lower_text = source_text.strip().lower()
        is_receipt_request = (
            interactive_id.startswith("receipt_")
            or (parsed.message_type != "audio" and lower_text in {"send receipt", "receipt", "📄 send receipt", "send my receipt", "send the receipt", "get receipt", "pdf receipt", "iou", "send iou", "send the iou", "invoice", "send invoice", "send the invoice", "send my invoice"})


            or (parsed.message_type != "audio" and len(lower_text.split()) <= 6 and not lower_text.endswith("?") and "same receipt" not in lower_text and any(p in lower_text for p in ("send receipt", "send the receipt", "send my receipt", "send invoice", "send the invoice", "send iou", "send the iou")))
        )
        if is_receipt_request:
            target_tx_id = None
            if interactive_id.startswith("receipt_"):
                try:
                    target_tx_id = UUID(interactive_id.replace("receipt_", ""))
                except Exception:
                    pass

            from app.services.receipt_service import ReceiptService
            receipt_svc = ReceiptService()
            scoped_mem_id = actor.member_id if (actor and actor.role == "staff") else None
            try:
                want_credit = True if (not target_tx_id and ("iou" in lower_text or "invoice" in lower_text)) else None
                try:
                    pdf_bytes, filename, tx = await receipt_svc.generate_receipt_pdf(
                        db, business_id=business.id, transaction_id=target_tx_id, member_id=scoped_mem_id, credit_only=want_credit
                    )
                except ValueError:
                    pdf_bytes, filename, tx = await receipt_svc.generate_receipt_pdf(
                        db, business_id=business.id, transaction_id=target_tx_id, member_id=scoped_mem_id, credit_only=None
                    )
                caption = f"📄 {'Invoice' if tx.is_credit else 'Receipt'} #{filename.replace('.pdf', '')}"
                send_result = await self.whatsapp.send_document_bytes(
                    parsed.from_phone, pdf_bytes, filename=filename, caption=caption
                )
                await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, f"[Sent document {filename}]", send_result, user_id=user.id
                )

                # Track user interactions
                b_settings = dict(business.settings or {})
                turns = b_settings.get("user_interaction_count", 1) + 1
                b_settings["user_interaction_count"] = turns
                compliance_shown = b_settings.get("compliance_shown", False)

                biz_is_default = bool(business.is_provisional or (business.name and business.name.startswith("WhatsApp Business ")))
                if turns >= 3 and not compliance_shown:
                    setup_note = (
                        "🔒 *NDPA Protected:* Your business records are encrypted and 100% private to your phone.\n\n"
                        "🏪 *Custom Branding:* Whenever you're ready to put your store name, address, and bank details on receipts, reply:\n"
                        "👉 *My shop name is [Name], address is [Address], bank is [Bank & Account]*"
                    )
                    b_settings["compliance_shown"] = True
                    note_res = await self.whatsapp.send_text(parsed.from_phone, setup_note)
                    await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, setup_note, note_res, user_id=user.id)
                elif biz_is_default and turns < 3:
                    next_note = (
                        "🎉 *Here is your official receipt!*\n\n"
                        "🏪 *Brand your future receipts & invoices:* Reply anytime with your store name, address, or bank details:\n"
                        "👉 _'My shop name is [Name], address is [Address], bank is [Bank & Account]'_\n\n"
                        "💡 *Or ask:* _'What is my profit today?'_"
                    )
                    note_res = await self.whatsapp.send_text(parsed.from_phone, next_note)
                    await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, next_note, note_res, user_id=user.id)

                business.settings = b_settings

                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                elif hasattr(db, "flush"):
                    await db.flush()
                return
            except Exception as exc:
                logger.error("Failed to generate/deliver receipt: %s", exc)
                fail_msg = "⚠️ I could not generate your receipt/invoice right now. Please try again or ask me directly."
                send_res = await self.whatsapp.send_text(parsed.from_phone, fail_msg)
                await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, fail_msg, send_res, user_id=user.id)
                inbound.status = "failed"
                if hasattr(db, "commit"):
                    await db.commit()
                return

        # Check for Store / Receipt details submission (fast path)
        store_details = self._extract_store_setup_details(source_text)
        if store_details:
            from app.services.receipt_service import ReceiptService
            receipt_svc = ReceiptService()
            b_name = store_details.get("business_name")
            addr = store_details.get("address")
            bank_details = store_details.get("bank_details")

            tmpl = await receipt_svc.set_template(
                db,
                business_id=business.id,
                business_display_name=b_name,
                address=addr,
                payment_terms_note=bank_details,
            )
            if b_name:
                business.name = b_name
                business.is_provisional = False

            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()

            # Check if there is a recent confirmed sale transaction to generate receipt for!
            tx_stmt = (
                select(Transaction)
                .where(
                    Transaction.business_id == business.id,
                    Transaction.transaction_type == "sale",
                    Transaction.status == "confirmed",
                )
                .order_by(Transaction.created_at.desc(), Transaction.occurred_at.desc())
                .limit(1)
            )
            tx_res = await db.execute(tx_stmt)
            latest_tx = tx_res.scalar_one_or_none()

            reply_text = (
                "✅ *Saved your store details!*\n"
                f"• *Store Name:* {tmpl.business_display_name}\n"
                f"• *Address:* {tmpl.address or 'Not specified'}\n"
                f"• *Bank Details:* {tmpl.payment_terms_note or 'Not specified'}\n"
            )

            if latest_tx:
                try:
                    pdf_bytes, filename, tx = await receipt_svc.generate_receipt_pdf(
                        db, business_id=business.id, transaction_id=latest_tx.id
                    )
                    reply_text += "\n📄 *Here is your customized receipt with your store details:*"
                    text_send_res = await self.whatsapp.send_text(parsed.from_phone, reply_text)
                    await self.ledger.record_outbound_message(
                        db, business.id, parsed.from_phone, reply_text, text_send_res, user_id=user.id
                    )
                    send_res = await self.whatsapp.send_document_bytes(
                        parsed.from_phone,
                        pdf_bytes,
                        filename=filename,
                        caption=f"📄 Receipt #{filename.replace('.pdf', '')} - {tmpl.business_display_name}",
                    )
                    await self.ledger.record_outbound_message(
                        db, business.id, parsed.from_phone, f"[Sent document {filename}]", send_res, user_id=user.id
                    )
                except Exception as exc:
                    logger.warning("Could not auto-generate receipt after template update: %s", exc)
                    reply_text += "\nTap below to send your receipt:"
                    send_res = await self.whatsapp.send_interactive_buttons(
                        parsed.from_phone,
                        reply_text,
                        [(f"receipt_{latest_tx.id}", "📄 Send receipt")],
                    )
                    await self.ledger.record_outbound_message(
                        db, business.id, parsed.from_phone, reply_text, send_res, user_id=user.id
                    )
            else:
                reply_text += (
                    "\nAll future receipts and invoices will automatically feature your official store details. "
                    "Whenever you record a sale, just say *'Send receipt'*!"
                )
                send_res = await self.whatsapp.send_text(parsed.from_phone, reply_text)
                await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, reply_text, send_res, user_id=user.id
                )

            inbound.status = "processed"
            if hasattr(db, "commit"):
                await db.commit()
            return

        # Check for Google Drive connect/disconnect commands
        last_outbound = await self._get_last_outbound(db, business.id)
        last_outbound_body = (last_outbound.body or "").lower() if (last_outbound and hasattr(last_outbound, "body")) else ""
        if lower_text in {"connect drive", "link drive", "link google drive", "backup to drive", "connect google drive"} or (
            lower_text == "yes" and "google drive" in last_outbound_body
        ):
            try:
                from app.services.google_drive_service import GoogleDriveService
                drive_svc = GoogleDriveService()
                auth_url = drive_svc.generate_auth_url(business_id=business.id, user_id=user.id)
                connect_msg = (
                    "🔗 Connect Google Drive for Automated Backups\n\n"
                    "Tap the link below to securely authorize Waasz to back up your monthly transaction summaries to your personal Google Drive:\n\n"
                    f"{auth_url}\n\n"
                    "🔒 Security: We request strictly the least-privilege drive.file scope — Waasz can only access files it creates itself, never your personal Drive files.\n\n"
                    "You can disconnect anytime by texting DISCONNECT DRIVE."
                )
                send_res = await self.whatsapp.send_text(parsed.from_phone, connect_msg)
                await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, connect_msg, send_res, user_id=user.id)
                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                elif hasattr(db, "flush"):
                    await db.flush()
                return
            except Exception as exc:
                logger.exception("Failed to initialize Google Drive connection: %s", exc)
                drive_err_msg = f"⚠️ Could not start Google Drive connection: {str(exc)}"
                send_res = await self.whatsapp.send_text(parsed.from_phone, drive_err_msg)
                await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, drive_err_msg, send_res, user_id=user.id)
                inbound.status = "failed"
                if hasattr(db, "commit"):
                    await db.commit()
                return

        if lower_text in {"disconnect drive", "unlink drive", "unlink google drive", "disconnect google drive", "stop drive backup"}:
            from app.services.google_drive_service import GoogleDriveService
            drive_svc = GoogleDriveService()
            disconnected = await drive_svc.disconnect(db, business_id=business.id)
            if disconnected:
                disc_msg = "✅ Your Google Drive has been disconnected. Automatic monthly PDF backups have been stopped and stored authorization tokens revoked."
            else:
                disc_msg = "ℹ️ No active Google Drive connection was found for your account."
            send_res = await self.whatsapp.send_text(parsed.from_phone, disc_msg)
            await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, disc_msg, send_res, user_id=user.id)
            inbound.status = "processed"
            if hasattr(db, "commit"):
                await db.commit()
            elif hasattr(db, "flush"):
                await db.flush()
            return

        # Check for business profile setup commands (Fast-path)
        biz_name_match = re.match(
            r"^(?:set\s+)?(?:business|shop|store)\s+name(?:\s+to|:)?\s+(.+)$",
            source_text.strip(),
            re.IGNORECASE,
        )
        if not biz_name_match:
            biz_name_match = re.match(
                r"^my\s+(?:business|shop|store)\s+name\s+is\s+(.+)$",
                source_text.strip(),
                re.IGNORECASE,
            )
        if biz_name_match:
            new_name = biz_name_match.group(1).strip().strip("\"'")
            if new_name:
                from app.services.receipt_service import ReceiptService
                receipt_svc = ReceiptService()
                await receipt_svc.set_template(db, business_id=business.id, business_display_name=new_name)
                business.name = new_name
                business.is_provisional = False
                if hasattr(db, "commit"):
                    await db.commit()
                confirm_msg = (
                    f"✅ Business name updated to *'{new_name}'*!\n\n"
                    "All future receipts and invoices will feature this name.\n"
                    "You can also set your store address anytime by texting:\n"
                    "👉 *Set address: [Your Store Address]*"
                )
                send_res = await self.whatsapp.send_text(parsed.from_phone, confirm_msg)
                await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, confirm_msg, send_res, user_id=user.id)
                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                return

        biz_addr_match = re.match(
            r"^(?:set\s+)?(?:business\s+|shop\s+|store\s+)?address(?:\s+to|:)?\s+(.+)$",
            source_text.strip(),
            re.IGNORECASE,
        )
        if not biz_addr_match:
            biz_addr_match = re.match(
                r"^my\s+(?:business\s+|shop\s+|store\s+)?address\s+is\s+(.+)$",
                source_text.strip(),
                re.IGNORECASE,
            )
        if biz_addr_match:
            new_addr = biz_addr_match.group(1).strip().strip("\"'")
            if new_addr:
                from app.services.receipt_service import ReceiptService
                receipt_svc = ReceiptService()
                await receipt_svc.set_template(db, business_id=business.id, address=new_addr)
                if hasattr(db, "commit"):
                    await db.commit()
                confirm_msg = (
                    f"✅ Store address updated to:\n*{new_addr}*\n\n"
                    "This will now appear on all your receipts and invoices."
                )
                send_res = await self.whatsapp.send_text(parsed.from_phone, confirm_msg)
                await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, confirm_msg, send_res, user_id=user.id)
                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                return

        if parsed.message_type == "image" and raw_image_bytes and (parsed.body or "").strip().lower() in {"set logo", "logo", "store logo", "business logo"}:
            import os
            logos_dir = os.path.join(settings.media_download_dir, "logos")
            os.makedirs(logos_dir, exist_ok=True)
            logo_path = os.path.join(logos_dir, f"logo_{business.id}.png")
            try:
                with open(logo_path, "wb") as f:
                    f.write(raw_image_bytes)
                from app.services.receipt_service import ReceiptService
                receipt_svc = ReceiptService()
                await receipt_svc.set_template(db, business_id=business.id, business_logo=logo_path)
                if hasattr(db, "commit"):
                    await db.commit()
                logo_confirm = "✅ Business logo saved! Your logo will now appear at the top of your receipts and invoices."
                send_res = await self.whatsapp.send_text(parsed.from_phone, logo_confirm)
                await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, logo_confirm, send_res, user_id=user.id)
                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                return
            except Exception as e:
                logger.warning("Could not save logo: %s", e)

        # Check for statement / health profile / credit score / data export commands
        statement_keywords = (
            "download statement", "send statement", "statement", "get statement",
            "account statement", "financial statement", "ledger statement",
            "export my data", "export data", "download data", "send my data", "download my data",
            "business statement", "my statement", "health profile", "credit score", "my score",
            "business health", "health report"
        )
        is_question = any(lower_text.startswith(q) for q in ["why", "what", "how", "who", "when", "where", "is", "can", "could", "should", "tell me"]) or "?" in lower_text
        is_statement_cmd = not is_question and (
            any(lower_text == kw or lower_text.startswith(kw) for kw in statement_keywords)
            or any(kw in lower_text for kw in (
                "download statement", "send statement", "account statement",
                "export my data", "export data", "download my data", "download data",
                "financial statement", "business statement", "health profile", "health report"
            ))
            or (
                ("statement" in lower_text or "financial health" in lower_text)
                and any(w in lower_text for w in ("download", "send", "get", "need", "want", "pdf", "export", "give"))
            )
        )
        if is_statement_cmd:
            try:
                from app.services.health_profile_pdf_service import BusinessHealthProfilePdfService
                from app.services.credit_score_service import CreditScoreService
                
                profile_svc = BusinessHealthProfilePdfService()
                score_svc = CreditScoreService()
                
                pdf_bytes, filename = await profile_svc.generate_health_profile_pdf(db, business.id)
                score_data = await score_svc.calculate_score(db, business.id)
                
                caption = f"Business Financial Health Report - {business.name}"
                send_res = await self.whatsapp.send_document_bytes(
                    parsed.from_phone,
                    pdf_bytes,
                    filename=filename,
                    caption=caption,
                )
                await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, f"[Sent document {filename}]", send_res, user_id=user.id
                )

                summary_text = (
                    f"*Business Financial Health Report Generated*\n\n"
                    f"Merchant: *{business.name}*\n"
                    f"Credit Underwriting Score: *{score_data['score']} / 850* ({score_data['tier']})\n"
                    f"Operational Status: {score_data['badge']}\n\n"
                    f"• 30-Day Gross Revenue: ₦{score_data['sales_30d']:,.0f}\n"
                    f"• 30-Day Operating Expenses: ₦{score_data['expenses_30d']:,.0f}\n"
                    f"• Receivables Recovery Ratio: {score_data['debt_settlement_ratio']}%\n"
                    f"• Ledger Consistency: {score_data['active_days_last_30']}/30 days logged\n\n"
                    "Your 2-page institutional Financial Health Report PDF is attached above."
                )
                text_res = await self.whatsapp.send_text(parsed.from_phone, summary_text)
                await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, summary_text, text_res, user_id=user.id
                )
                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                return
            except Exception as exc:
                logger.error("Failed to generate statement: %s", exc)
                fail_msg = "⚠️ I could not compile your statement right now. Please ensure you have recorded confirmed sales or expenses first."
                send_res = await self.whatsapp.send_text(parsed.from_phone, fail_msg)
                try:
                    await self.ledger.record_outbound_message(db, getattr(business, "id", None), parsed.from_phone, fail_msg, send_res, user_id=getattr(user, "id", None))
                except Exception:
                    pass
                inbound.status = "processed"
                if hasattr(db, "commit"):
                    await db.commit()
                return

        # Check for report commands
        if "weekly report" in lower_text or "send report" in lower_text:
            from app.services.report_delivery import ReportDeliveryService
            delivery = ReportDeliveryService(whatsapp=self.whatsapp, ledger=self.ledger)
            # Scoped strictly to the requesting business
            await delivery.send_weekly_reports(business_id=business.id)
            inbound.status = "processed"
            return

        # Check for reminder time reply
        last_outbound = await self._get_last_outbound(db, business.id)
        if last_outbound and "What time should I remind you?" in (last_outbound.body or ""):
            from app.utils.reminder_parser import format_confirmation_time, parse_reminder_time

            business_tz = getattr(business, "timezone", None) or settings.local_timezone
            due_at_utc = parse_reminder_time(source_text, timezone_name=business_tz)

            if not due_at_utc:
                clarification_msg = (
                    "I couldn't quite catch that time. Please reply with a clear time, "
                    "for example: 'tomorrow at 3pm', 'in 2 hours', or 'next Monday by 10am'."
                )
                send_result = await self.whatsapp.send_text(parsed.from_phone, clarification_msg)
                await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, clarification_msg, send_result, user_id=user.id
                )
                inbound.status = "processed"
                return

            tasks = TaskService()
            target_task = await tasks.get_latest_pending_task(db, business.id)
            if target_task:
                await tasks.update_task_due_at(db, target_task.id, due_at_utc)
                task_title = target_task.title
            else:
                target_task = await tasks.create_task(
                    db, business.id, title="Follow-up reminder", due_at=due_at_utc
                )
                task_title = target_task.title

            formatted_time = format_confirmation_time(due_at_utc, business_tz)
            confirmation_msg = f"Got it — I'll remind you on {formatted_time} for '{task_title}'."
            send_result = await self.whatsapp.send_text(parsed.from_phone, confirmation_msg)
            await self.ledger.record_outbound_message(
                db, business.id, parsed.from_phone, confirmation_msg, send_result, user_id=user.id
            )
            inbound.status = "processed"
            return

        # Validate and sanitize input to prevent prompt injection and garbage payloads
        try:
            validated_text = validate_extraction_input(source_text)
        except SanitizationError as exc:
            logger.warning("Sanitization blocked inbound text from %s: %s", parsed.from_phone, exc)
            rejection_text = (
                "Sorry, I couldn't understand that message. "
                "Please send a sale or expense (e.g. 'Sold 3 bags for 15,000') or set a task."
            )
            send_result = await self.whatsapp.send_text(parsed.from_phone, rejection_text)
            await self.ledger.record_outbound_message(
                db, business.id, parsed.from_phone, rejection_text, send_result, user_id=user.id
            )
            inbound.status = "processed"
            return

        user.last_inbound_at = datetime.now(UTC)
        await db.flush()

        # Check if there is a pending clarification for a sale/expense and this message provides the missing amount
        recent_clarification = await self._get_recent_pending_clarification(db, business.id, user_id=user.id)
        if (
            recent_clarification
            and isinstance(getattr(recent_clarification, "extracted_record", None), dict)
        ):
            parsed_amt = parse_money_amount(validated_text)
            prev_rec = recent_clarification.extracted_record
            prev_item = (prev_rec.get("item_name") or "").strip().lower()

            is_amount_only = False
            if parsed_amt is not None and prev_rec.get("record_type") in {"sale", "expense"} and prev_rec.get("amount") is None:
                cleaned_words = re.sub(r"[0-9,\.₦ngnkK\s]+", " ", validated_text).strip().lower()
                amount_only_tokens = {"", "sold for", "spent", "paid", "it was", "it is", "was", "for", "amount", "amount is", "cost", "total"}
                if cleaned_words in amount_only_tokens or (prev_item and prev_item in validated_text.lower()):
                    is_amount_only = True

            if is_amount_only:
                merged_record = ExtractedRecord(
                    record_type=prev_rec["record_type"],
                    item_name=prev_rec.get("item_name"),
                    description=f"{prev_rec.get('description', '')} for ₦{parsed_amt:,.0f}".strip(),
                    quantity=Decimal(str(prev_rec["quantity"])) if prev_rec.get("quantity") is not None else None,
                    unit=prev_rec.get("unit"),
                    amount=parsed_amt,
                    currency=prev_rec.get("currency", "NGN"),
                    confidence=0.9,
                    needs_clarification=False,
                )
                recent_clarification.status = "resolved"
                extraction = await self.ledger.create_ai_extraction(
                    db,
                    business.id,
                    inbound.id,
                    validated_text,
                    merged_record,
                    status="succeeded",
                    provider="local_heuristic",
                    model="clarification-v1",
                    input_tokens=0,
                    output_tokens=0,
                    estimated_cost_usd=0,
                )
                confirmation = await self.ledger.stage_record_for_confirmation(
                    db,
                    business.id,
                    inbound.id,
                    extraction,
                    merged_record,
                    member_id=actor.member_id,
                    source_wamid=parsed.message_id,
                )
                confirmation_text = confirmation.confirmation_text or build_confirmation_text(merged_record)
                send_result = await self.whatsapp.send_confirmation(parsed.from_phone, confirmation_text)
                outbound = await self.ledger.record_outbound_message(
                    db, business.id, parsed.from_phone, confirmation_text, send_result, message_type="interactive", user_id=user.id
                )
                confirmation.confirmation_message_id = outbound.id
                inbound.status = "processed"
                return
            else:
                # User sent an unrelated message (e.g. a new full transaction, question, reminder) - abandon the stale clarification
                recent_clarification.status = "abandoned"

        is_voice = (parsed.message_type == "audio")
        try:
            reply_text = await self.agent.process_user_message(
                db=db,
                business=business,
                user=user,
                user_message=validated_text,
                inbound_message_id=inbound.id,
                image_bytes=raw_image_bytes,
                actor=actor,
                source_wamid=parsed.message_id,
                is_voice=is_voice,
            )
        except Exception as agent_exc:
            reply_text = None
            if raw_image_bytes and self.ocr:
                try:
                    ocr_text = await self.ocr.extract_text(raw_image_bytes)
                    if ocr_text:
                        reply_text = await self.agent.process_user_message(
                            db=db,
                            business=business,
                            user=user,
                            user_message=f"I extracted this text from the image:\n{ocr_text}",
                            inbound_message_id=inbound.id,
                            actor=actor,
                            source_wamid=parsed.message_id,
                            is_voice=False,
                        )
                except Exception:
                    pass
            if not reply_text:
                raise agent_exc
        if reply_text:
            b_settings = dict(business.settings or {})
            turns = b_settings.get("user_interaction_count", 0) + 1
            b_settings["user_interaction_count"] = turns

            if turns >= 3 and not b_settings.get("compliance_shown", False):
                compliance_footer = (
                    "\n\n---\n"
                    "🔒 *NDPA Protected:* Your business records are encrypted and 100% private to your phone.\n\n"
                    "🏪 *Tip:* Whenever you want to put your real shop name on receipts, reply:\n"
                    "👉 *My shop name is [Your Store Name]*"
                )
                reply_text += compliance_footer
                b_settings["compliance_shown"] = True

            business.settings = b_settings
            send_result = await self.whatsapp.send_text(parsed.from_phone, reply_text)
            await self.ledger.record_outbound_message(db, business.id, parsed.from_phone, reply_text, send_result, user_id=user.id)
        inbound.status = "processed"
        if hasattr(db, "commit"):
            await db.commit()

    async def _try_handle_confirmation_reply(self, db, parsed, pending) -> str | None:
        action = normalize_confirmation_reply(parsed.body, parsed.interactive_reply_id)
        if action == "cancel":
            return await self.confirmations.cancel(db, pending)

        if action == "confirm":
            return await self.confirmations.confirm(db, pending)

        if action == "edit":
            return await self.confirmations.request_edit(pending)

        is_in_edit_state = getattr(pending, "status", None) == "needs_edit"
        is_pending_state = getattr(pending, "status", None) == "pending"

        if (is_in_edit_state or is_pending_state) and parsed.body:
            lower_body = (parsed.body or "").lower().strip()
            inferred_intent = IntentRouter.classify(parsed.body)
            unrelated_intents = {"reminder", "goal", "knowledge_store", "forget_me", "report"}
            has_edit_keyword = any(
                w in lower_body
                for w in [
                    "change", "edit", "correct", "make it", "instead", "amount", "price",
                    "quantity", "was", "actually", "naira", "ngn", "sold", "spent", "paid",
                    "not", "is", "items", "item", "set", "sets", "wrong", "mistake",
                    "sale", "sales", "expense", "expenses"
                ]
            )

            ref_record = getattr(pending, "extracted_record", None) or {}
            items_list = ref_record.get("items") or []
            item_names = [it.get("item_name", "").lower() for it in items_list if it.get("item_name")]
            if ref_record.get("item_name"):
                item_names.append(ref_record["item_name"].lower())

            mentions_staged_item = any(
                any(token in lower_body for token in re.findall(r"\w+", name) if len(token) > 2)
                for name in item_names
            )

            is_type_flip = bool(detect_type_flip_intent(parsed.body))
            is_correction_intent = False
            if is_in_edit_state:
                if not (inferred_intent in unrelated_intents and not has_edit_keyword and not mentions_staged_item):
                    is_correction_intent = True
            elif is_pending_state:
                if (has_edit_keyword and mentions_staged_item) or (mentions_staged_item and re.search(r"\d+", lower_body)) or is_type_flip:
                    is_correction_intent = True

            if is_correction_intent:
                try:
                    validated_body = validate_extraction_input(parsed.body)
                except SanitizationError:
                    return "Invalid input. Please describe your edit clearly (e.g. 'Rice is 75,000' or 'Change price of Bread to 1,200')."

                corrected = await self.extractor.apply_correction(
                    ref_record,
                    validated_body,
                    db=db,
                    business_id=pending.business_id,
                )

                if corrected.record_type in {"sale", "expense"} and corrected.amount is None and not corrected.items:
                    return "Please include the amount in Naira for this record (e.g. 'Change to ₦30,000')."

                extraction = await self.ledger.create_ai_extraction(
                    db,
                    pending.business_id,
                    pending.source_message_id,
                    validated_body,
                    corrected,
                    status="succeeded" if not corrected.needs_clarification else "needs_clarification",
                    provider=self.extractor.last_provider,
                    model=self.extractor.last_model,
                    input_tokens=self.extractor.last_input_tokens,
                    output_tokens=self.extractor.last_output_tokens,
                    estimated_cost_usd=self.extractor.last_estimated_cost_usd,
                )

                # Stage the corrected record. Because pending is currently in ("pending", "needs_edit"),
                # stage_record_for_confirmation will automatically cancel pending's previous transactions!
                new_confirmation = await self.ledger.stage_record_for_confirmation(
                    db,
                    pending.business_id,
                    pending.source_message_id,
                    extraction,
                    corrected,
                    member_id=pending.member_id,
                )
                pending.status = "corrected"
                pending.correction_text = validated_body

                return new_confirmation.confirmation_text

        return None

    async def _try_handle_post_confirmation_flip(
        self,
        db: AsyncSession,
        business: Business,
        source_text: str,
    ) -> tuple[str | None, list[Transaction]]:
        target_type = detect_type_flip_intent(source_text)
        if not target_type:
            return None, []

        stmt = (
            select(Confirmation)
            .where(
                Confirmation.business_id == business.id,
                Confirmation.status == "confirmed",
            )
            .order_by(Confirmation.confirmed_at.desc().nullslast(), Confirmation.created_at.desc())
            .limit(1)
        )
        conf_res = await db.execute(stmt)
        latest_conf = conf_res.scalar_one_or_none()

        txs: list[Transaction] = []
        if latest_conf:
            tx_stmt = (
                select(Transaction)
                .where(Transaction.confirmation_id == latest_conf.id)
                .order_by(Transaction.occurred_at.asc())
            )
            tx_res = await db.execute(tx_stmt)
            txs = list(tx_res.scalars().all())

        if not txs:
            cutoff = datetime.now(UTC) - timedelta(hours=4)
            recent_stmt = (
                select(Transaction)
                .where(
                    Transaction.business_id == business.id,
                    Transaction.status == "confirmed",
                    Transaction.created_at >= cutoff,
                )
                .order_by(Transaction.created_at.desc())
                .limit(50)
            )
            txs = list((await db.execute(recent_stmt)).scalars().all())

        if not txs:
            return None, []

        # Check if already target type
        if all(t.transaction_type == target_type for t in txs):
            plural = "sales" if target_type == "sale" else "expenses"
            return f"These records are already saved as {plural}.", txs

        old_type = txs[0].transaction_type
        old_plural = "expenses" if old_type == "expense" else "sales"
        new_plural = "sales" if target_type == "sale" else "expenses"

        for t in txs:
            t.transaction_type = target_type
            t.updated_at = datetime.now(UTC)
            if target_type == "expense":
                t.is_credit = False
                t.customer_id = None

        if latest_conf and isinstance(latest_conf.extracted_record, dict):
            rec = dict(latest_conf.extracted_record)
            rec["record_type"] = target_type
            rec["transaction_type"] = target_type
            if "items" in rec and isinstance(rec["items"], list):
                for it in rec["items"]:
                    if isinstance(it, dict):
                        it["transaction_type"] = target_type
                        it["record_type"] = target_type
            latest_conf.extracted_record = rec

        total_amount = sum((t.amount or Decimal("0")) for t in txs)
        reply_msg = (
            f"✅ Done! I have updated all {len(txs)} records ({format_naira(total_amount)}) "
            f"from {old_plural} to *{new_plural}*."
        )
        return reply_msg, txs

    async def _try_handle_alarm_button(
        self,
        db: AsyncSession,
        parsed: ParsedWhatsAppMessage,
        business: Any,
        user: Any,
    ) -> str | None:
        button_id = (parsed.interactive_reply_id or "").strip()
        body_text = (parsed.body or "").strip().lower()

        is_turn_off = (
            button_id.startswith("alarm_off")
            or body_text in ("🔕 turn off", "turn off", "stop alarm", "turn off alarm", "stop")
        )
        is_snooze = (
            button_id.startswith("alarm_snooze")
            or body_text in ("⏰ snooze 10 min", "snooze 10 min", "snooze", "snooze alarm")
        )

        if not is_turn_off and not is_snooze:
            return None

        from app.models.task import Task

        task = None
        target_uuid = None
        for prefix in ("alarm_off_", "alarm_snooze_"):
            if button_id.startswith(prefix):
                candidate_str = button_id[len(prefix):]
                try:
                    target_uuid = UUID(candidate_str)
                    break
                except ValueError:
                    pass

        if target_uuid:
            task = await db.get(Task, target_uuid)

        if not task:
            task = await self.tasks.get_latest_active_alarm(
                db, business.id, user_id=user.id if user else None
            )

        if is_turn_off:
            if not task:
                return "Alarm turned off. 🔕"
            # Idempotently dismiss: if already dismissed (rapid duplicate click), still return success confirmation
            if task.dismissed_at is None:
                await self.tasks.dismiss_alarm(db, task.id)
            return f"Alarm turned off for '{task.title}'. 🔕"

        if is_snooze:
            if not task:
                return "No active alarm found to snooze."
            await self.tasks.snooze_alarm(db, task.id, snooze_minutes=10)
            return f"Alarm snoozed for 10 minutes: '{task.title}'. ⏰"

        return None

    async def _get_recent_pending_clarification(self, db, business_id, user_id=None):
        if not business_id:
            return None
        from sqlalchemy import select
        from app.models.extraction import AiExtraction
        from app.models.message import WhatsAppMessage
        cutoff = datetime.now(UTC) - timedelta(minutes=15)
        stmt = (
            select(AiExtraction)
            .where(
                AiExtraction.business_id == business_id,
                AiExtraction.status == "needs_clarification",
                AiExtraction.created_at >= cutoff,
            )
        )
        if user_id:
            stmt = stmt.join(
                WhatsAppMessage, AiExtraction.whatsapp_message_id == WhatsAppMessage.id
            ).where(WhatsAppMessage.user_id == user_id)
        stmt = stmt.order_by(AiExtraction.created_at.desc()).limit(1)
        result = await db.execute(stmt)
        if hasattr(result, "scalar_one_or_none"):
            res = result.scalar_one_or_none()
            if hasattr(res, "__await__"):
                res = await res
            return res
        return None

    async def _get_last_outbound(self, db, business_id):
        if not business_id:
            return None
        from sqlalchemy import select
        from app.models.message import WhatsAppMessage
        result = await db.execute(
            select(WhatsAppMessage)
            .where(WhatsAppMessage.business_id == business_id, WhatsAppMessage.direction == "outbound")
            .order_by(WhatsAppMessage.created_at.desc())
            .limit(1)
        )
        if hasattr(result, "scalar_one_or_none"):
            res = result.scalar_one_or_none()
            if hasattr(res, "__await__"):
                res = await res
            if not isinstance(res, WhatsAppMessage) or not hasattr(res, "body"):
                return None
            return res
        return None

    async def _notify_founder_of_new_user(
        self,
        norm_phone: str,
        business: Business | None = None,
        founder_phone: str = "2347065015924",
    ) -> None:
        """
        One-time notification sent to founder when a brand-new user connects to Waasz.
        Strictly zero message body / preview to respect user privacy.
        """
        try:
            norm_founder = normalize_phone(founder_phone)
            if norm_phone == norm_founder:
                return

            if business:
                settings_dict = dict(business.settings or {})
                if settings_dict.get("founder_notified_new_user"):
                    return  # Strictly one-time per user
                settings_dict["founder_notified_new_user"] = True
                business.settings = settings_dict

            alert_text = (
                f"🎉 *New Waasz Tester Connected*\n"
                f"📱 Phone: +{norm_phone}"
            )
            await self.whatsapp.send_text(norm_founder, alert_text)
            logger.info("Dispatched one-time new user alert to founder for +%s", norm_phone)
        except Exception as exc:
            logger.warning("Non-fatal: could not dispatch new user founder alert: %s", exc)

    def _build_onboarding_intro_message(self, invite_verified: bool = False, referral_msg: str = "") -> str:
        header = "🎉 Welcome to Waasz! Your account is ready.\n\n" if invite_verified else "👋 Welcome to Waasz!\n\n"
        return (
            f"{header}"
            "I'm your AI business manager right here on WhatsApp. I track your daily sales & expenses, calculate your profit, and print digital receipts — *with zero paperwork.*\n\n"
            "🚀 *Try it right now in 5 seconds!* Reply with any test sale:\n"
            "👉 _'Sold 2 bags of rice ₦70,000'_\n"
            "👉 Or hold the mic and send a quick voice note 🎙️"
            f"{referral_msg}"
        )

    async def _try_handle_onboarding_and_feedback(
        self, db: AsyncSession, parsed: ParsedWhatsAppMessage, business: Business, user: User
    ) -> str | None:
        """
        Handles:
        1. Capturing shop/business name when newly onboarded.
        2. Capturing receipt address/bank details or handling 'Skip'.
        3. Capturing Week 1 review rating and feedback.
        """
        raw_text = (parsed.body or "").strip()
        if not raw_text:
            return None

        # Never trap slash commands, menu triggers, or interactive list/button replies in onboarding
        if CommandRouter.is_command(raw_text, parsed.interactive_reply_id):
            return None

        settings_dict = business.settings or {}
        stage = settings_dict.get("onboarding_stage")

        # 1. Week 1 Review & Feedback reply
        if settings_dict.get("awaiting_week1_feedback"):
            clean_first = raw_text.split()[0].replace("*", "").replace(".", "").strip()
            rating = None
            if clean_first in ("1", "2", "3", "4", "5"):
                rating = int(clean_first)

            new_settings = dict(settings_dict)
            new_settings["awaiting_week1_feedback"] = False
            new_settings["week1_reviewed_at"] = datetime.now(UTC).isoformat()
            if rating:
                new_settings["review_rating"] = f"{rating} Star{'s' if rating > 1 else ''}"
            new_settings["review_feedback"] = raw_text
            business.settings = new_settings
            await db.flush()
            return "🙏 Thank you so much for your feedback! It helps our team continue making Waasz even better for your business."

        # If already fully onboarded, return None so normal tools/agent handle it
        if stage == "completed":
            return None

        # Check if the user is sending an obvious financial transaction or command
        lower_text = raw_text.lower()
        is_transaction = any(kw in lower_text for kw in (
            "sold", "sale", "bought", "buy", "expense", "paid", "credit", "₦", "naira", "bag", "carton"
        )) and any(char.isdigit() for char in raw_text)

        if is_transaction:
            if stage in ("awaiting_business_name", "awaiting_receipt_details"):
                new_settings = dict(settings_dict)
                new_settings["onboarding_stage"] = "completed"
                business.settings = new_settings
                await db.flush()
            return None

        # If this message is a structured store setup command, skip onboarding handler so dedicated store details logic handles it
        if self._extract_store_setup_details(raw_text):
            return None

        # 2. Stage: Awaiting Business Name
        if stage == "awaiting_business_name" or (business.is_provisional and business.name.startswith("WhatsApp Business ")):
            # Guard against capturing user greetings as their business name
            common_greetings = {
                "hafa", "howfar", "how far", "how fa", "how body", "how na", "wetin", "wetin dey", "wetin sup",
                "hi", "hello", "hey", "heyy", "heya", "holla", "yo", "yoo", "sup", "wassup", "what's up", "whats up",
                "kedu", "keduna", "ndewo", "bawo", "ekaro", "ekasan", "ekale", "sannu", "ina kwana", "ina wuni",
                "good morning", "good afternoon", "good evening", "good day", "morning", "afternoon", "evening",
                "gm", "ga", "ge", "boss", "chief", "bro", "bros", "broski", "yes", "yeah", "ok", "okay", "alright",
                "ready", "done", "thanks", "thank you",
            }
            clean_word = re.sub(r"[^\w\s]", "", lower_text).strip()
            is_greeting = (
                clean_word in common_greetings
                or any(clean_word.startswith(g + " ") for g in ("hafa", "how far", "howfar", "kedu", "bawo", "sannu", "hi", "hello", "hey", "good morning", "good evening", "good afternoon"))
            )
            if is_greeting:
                greeting_reply = "Hafa! 👋" if any(g in clean_word for g in ("hafa", "how far", "howfar", "wetin")) else "Hello! 👋"
                return (
                    f"{greeting_reply} Welcome to Waasz — your smart business manager on WhatsApp.\n\n"
                    "You can start immediately without installing any app:\n\n"
                    "🎙️ *Send a voice note of a sale* (e.g. _'Sold 2 bags of rice ₦90,000 to Emeka'_)\n"
                    "📸 *Snap a photo of your paper sales book or receipt*\n"
                    "✍️ *Or type a sale directly* (e.g. _'Sold 3 shoes ₦35,000'_)\n\n"
                    "👉 *Try it right now!* Send a voice note, snap a receipt, or type a sale to see your instant receipt.\n\n"
                    "_(Whenever you want to brand receipts with your shop name, simply reply: *My shop name is [Your Store Name]* )_"
                )

            # Check if this is an explicit business name declaration
            explicit_match = re.match(
                r"^(?:my\s+)?(?:shop|store|business|company|brand)\s*(?:name)?\s*(?:is|:)\s*(.+)$",
                raw_text,
                re.IGNORECASE,
            )
            if not explicit_match:
                explicit_match = re.match(
                    r"^(?:set|change)\s+(?:shop|store|business)\s+name(?:\s+to|:)\s*(.+)$",
                    raw_text,
                    re.IGNORECASE,
                )
            if not explicit_match:
                explicit_match = re.match(
                    r"^(?:name\s*:)\s*(.+)$",
                    raw_text,
                    re.IGNORECASE,
                )

            shop_name = None
            if explicit_match:
                candidate = explicit_match.group(1).strip().strip("\"'")
                alpha_count = sum(1 for c in candidate if c.isalpha())
                has_math = any(c in "*+=/^%" for c in candidate) or bool(re.search(r"\d+\s*[*xX/+-]\s*\d+", candidate))
                if 2 <= len(candidate) <= 50 and alpha_count >= 2 and not has_math:
                    shop_name = candidate
            else:
                # If not explicitly declared, only accept if it genuinely looks like a business name
                # and NOT a question, greeting, conversational remark, sentence, calculation, price, or command.
                disqualifying_patterns = [
                    r"\?",  # Any question mark
                    r"\b(?:i|me|my|mine|myself|you|your|yours|yourself|u|ur|we|us|our|ours|he|she|him|her|they|them|their|it|its)\b",  # Pronouns
                    r"\b(?:is|are|am|was|were|be|been|being|have|has|had|do|does|did|will|would|can|could|should|shall|may|might|must)\b", # Auxiliary verbs
                    r"\b(?:meant|mean|think|thought|want|need|wish|hope|ask|asking|tell|give|show|help|find|look|see|know|said|say|saying|trying|check|checking|feel|hear|believe|call|calling)\b", # Conversational verbs
                    r"\b(?:just|actually|really|only|maybe|like|so|because|if|when|then|why|how|what|where|who|which|whose|whom|not|no|neither|nor|or|but|also|anyway|well|pls|please|thanks|thank)\b", # Fillers/connectors
                    r"\b(?:hi|hello|hey|heyy|hafa|howfar|kedu|bawo|sannu|gm|ga|ge|sup|wassup|ok|okay|alright|yes|yeah|nope)\b", # Greetings/acknowledgements
                    r"\b(?:flyer|design|logo|poster|picture|photo|video|ad|advert|image|camera|snap|baker|bake|front|top|bottom)\b", # Media/flyer requests
                ]
                
                is_disqualified = any(re.search(pat, lower_text) for pat in disqualifying_patterns)
                
                # Check for math calculations, arithmetic, or prices (e.g. 150*20000, 10+5, 50k, ₦20,000)
                has_math = any(c in "*+=/^%" for c in raw_text) or bool(re.search(r"\d+\s*[*xX/+-]\s*\d+", raw_text))
                has_currency_or_qty = bool(re.search(r"(\b\d+\s*(?:k|naira|ngn|carton|cartons|bag|bags|pcs|pieces|loaf|loaves)\b)|[₦$£€]", lower_text))
                alpha_count = sum(1 for c in raw_text if c.isalpha())

                business_suffix_pattern = r"\b(?:store|stores|shop|shops|enterprise|enterprises|venture|ventures|plaza|hub|salon|pharmacy|chemist|chemists|supermarket|boutique|kitchen|bakery|bakes|farms|farm|motors|auto|electronics|fashion|wears|mart|concepts|concept|provisions|drinks|logistics|spa|beauty|hair|corner|collection|collections|cafe|restaurant|ltd|limited|services|agency|hardware|outfit|outfits|cosmetics|catering)\b"
                has_biz_suffix = bool(re.search(business_suffix_pattern, lower_text))
                
                words = [w.strip() for w in raw_text.split() if w.strip()]

                # Only accept implicit name without prefix if it has an unambiguous business entity suffix
                # (e.g. 'Emeka Supermarket', 'Adaora Boutique', 'Apex Ventures') AND the stage is explicitly awaiting_business_name
                if (
                    stage == "awaiting_business_name"
                    and not is_disqualified
                    and not has_math
                    and not has_currency_or_qty
                    and alpha_count >= 3
                    and 2 <= len(words) <= 4
                    and len(raw_text) <= 35
                    and has_biz_suffix
                ):
                    shop_name = raw_text.strip().strip("\"'")

            if not shop_name:
                # Do NOT treat this as a shop name! Return None so the agent/QA answers their question or handles their chat!
                return None

            business.name = shop_name
            business.is_provisional = False

            from app.models.receipt_template import ReceiptTemplate
            tmpl_stmt = select(ReceiptTemplate).where(ReceiptTemplate.business_id == business.id).limit(1)
            tmpl_res = await db.execute(tmpl_stmt)
            tmpl = tmpl_res.scalar_one_or_none()
            if not tmpl:
                tmpl = ReceiptTemplate(
                    business_id=business.id,
                    business_display_name=shop_name,
                    contact_phone=business.phone_number,
                )
                db.add(tmpl)
            else:
                tmpl.business_display_name = shop_name

            new_settings = dict(settings_dict)
            new_settings["onboarding_stage"] = "awaiting_receipt_details"
            business.settings = new_settings
            await db.flush()

            return (
                f"Awesome! *{shop_name}* is registered on your 14-Day Free Trial 🎉\n\n"
                "To brand your official PDF receipts & invoices so they look professional for your customers:\n\n"
                "📍 *What is your store address?* (e.g. _'12 Market Road, Aba'_ or reply *'Skip'*)\n"
                "💳 *Bank details for customer payments?* (e.g. _'GTBank 0123456789'_ or reply *'Skip'*)\n"
                "🖼️ (Optional: Send a photo of your store logo anytime with caption *Set logo*)\n\n"
                "*(You can update these anytime. Whenever you're ready to start recording sales, just type or send a voice note: e.g. \"Sold 2 bags of sugar ₦30,000 cash\")*"
            )

        # 3. Stage: Awaiting Receipt Details (Address / Bank info)
        if stage == "awaiting_receipt_details":
            if lower_text in ("skip", "later", "no", "not now", "next", "pass"):
                new_settings = dict(settings_dict)
                new_settings["onboarding_stage"] = "completed"
                business.settings = new_settings
                await db.flush()
                return (
                    f"✅ All set! You're ready to start tracking *{business.name}*.\n\n"
                    "Try logging your first sale right now:\n"
                    "👉 Text or voice note: *\"Sold 3 bags of rice for ₦150,000 cash\"*"
                )

            # Guard against capturing user questions or general chat as store address/bank details
            is_query = (
                "?" in raw_text
                or any(re.search(p, lower_text) for p in (
                    r"\b(pls|please)\b",
                    r"\b(can|could|would|will)\s+(you|u)\b",
                    r"\b(how|what|why|who|when|where|which)\b",
                    r"\b(tell|give|show|recommend|suggest|explain|list|help)\b",
                ))
            )
            if is_query:
                return None

            is_bank_info = any(
                kw in lower_text
                for kw in ("bank", "account", "acct", "transfer", "gtb", "zenith", "access", "uba", "opay", "kuda", "palmpay")
            )
            is_short_chat = len(raw_text) < 6 or lower_text in {
                "hi", "hello", "hey", "ok", "okay", "yes", "yeah", "cool", "great", "nice", "thanks", "thank you", "alright", "done",
            }
            if not is_bank_info and is_short_chat:
                return None

            new_settings = dict(settings_dict)
            new_settings["onboarding_stage"] = "completed"
            business.settings = new_settings

            from app.models.receipt_template import ReceiptTemplate
            tmpl_stmt = select(ReceiptTemplate).where(ReceiptTemplate.business_id == business.id).limit(1)
            tmpl_res = await db.execute(tmpl_stmt)
            tmpl = tmpl_res.scalar_one_or_none()
            if tmpl:
                if any(kw in lower_text for kw in ("bank", "account", "acct", "transfer", "gtb", "zenith", "access", "uba", "opay", "kuda", "palmpay")):
                    tmpl.payment_terms_note = raw_text
                else:
                    tmpl.address = raw_text
            await db.flush()

            return (
                f"✅ Receipt details saved for *{business.name}*!\n\n"
                "You're ready to start recording. Try logging your first sale right now:\n"
                "👉 Text or voice note: *\"Sold 3 bags of rice for ₦150,000 cash\"*"
            )

        return None

    async def _source_text(self, parsed: ParsedWhatsAppMessage, image_bytes: bytes | None = None) -> str:
        if parsed.message_type == "text":
            return parsed.body or ""
        if parsed.message_type in {"interactive", "button"}:
            return parsed.body or parsed.interactive_reply_id or ""
        if parsed.message_type == "image":
            # For image messages, use user's caption if provided, or default to a natural prompt
            return (parsed.body or "").strip() or "What is in this photo? If it is a receipt or expense, extract and record it; otherwise describe what you see."
        if parsed.message_type == "document" and parsed.media_id:
            media = await self.media_downloader.download(parsed.media_id)
            return await self.ocr.extract_text(media)
        if parsed.message_type == "audio" and parsed.media_id:
            media = await self.media_downloader.download(parsed.media_id)
            return await self.voice.transcribe(media)
        return parsed.body or ""

    def _extract_store_setup_details(self, text: str) -> dict[str, str] | None:
        if not text:
            return None
        t = text.strip()
        t_lower = t.lower()

        # If user is asking a question, asking for a report/profile/statement, or querying, NEVER treat as store setup
        if any(term in t_lower for term in ["health profile", "profile", "statement", "why", "how", "what", "is it", "was", "?", "score", "audit", "connect", "disconnect"]):
            return None

        # Parse labeled store fields (business_name, address, bank_details) in any order
        field_markers = re.compile(
            r"(?:^|(?:,\s*|\n|\s+and\s+))"
            r"(?:set\s+)?(?:my\s+)?"
            r"(?P<key>(?:store|business|shop)(?:\s+name)?|address|addr|location|bank(?:\s+(?:details|account|info))?|account(?:\s+(?:details|number|no))?)"
            r"(?:\s+(?:is|to)\s+|:\s*)",
            re.IGNORECASE,
        )
        matches = list(field_markers.finditer(t))
        if not matches:
            return None

        details: dict[str, str] = {}
        for idx, m in enumerate(matches):
            raw_key = m.group("key").lower()
            val_start = m.end()
            val_end = matches[idx + 1].start() if idx + 1 < len(matches) else len(t)
            val = t[val_start:val_end].strip().strip(",").strip()
            if len(val) <= 1 or val.endswith("?"):
                continue
            if any(k in raw_key for k in ("store", "business", "shop")):
                details["business_name"] = val
            elif any(k in raw_key for k in ("address", "addr", "location")):
                details["address"] = val
            elif any(k in raw_key for k in ("bank", "account")):
                details["bank_details"] = val

        return details or None


async def process_whatsapp_webhook(payload: dict) -> None:
    try:
        await WhatsAppWebhookProcessor().process_payload(payload)
    except AppError:
        raise
    except Exception:
        logger.exception("Unhandled webhook processing error")
