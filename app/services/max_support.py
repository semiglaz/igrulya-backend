import re
from dataclasses import dataclass

from sqlalchemy import func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.support import MaxSupportDelivery, MaxSupportReceipt, SupportTicket

TEXT_LIMIT = 3000
MAX_USER_ID = 2**63 - 1
GREETING = "Здравствуйте! Напишите вопрос, чтобы зарегистрировать обращение. Не присылайте пароли, коды и данные карт."
OPERATOR_HELP = "Поддержка ИГРУЛИ. Ответ: /reply ИГ-123 текст. Закрыть: /close ИГ-123."
OPERATOR_COMMAND = re.compile(r"/(reply|close)\s+(?:ИГ-)?([0-9]{1,19})(?:\s+([\s\S]+))?", re.IGNORECASE)


@dataclass(frozen=True)
class Incoming:
    user_id: int
    message_id: str
    text: str


def allowed_operators(value: str) -> frozenset[int]:
    parts = {part for part in re.split(r"[,\s]+", value.strip()) if part}
    if not parts or len(parts) > 25 or any(not re.fullmatch(r"[1-9][0-9]{0,18}", x) for x in parts):
        return frozenset()
    ids = frozenset(map(int, parts))
    return ids if max(ids) <= MAX_USER_ID else frozenset()


def parse_update(update: object) -> Incoming | None:
    if not isinstance(update, dict):
        return None
    if update.get("update_type") == "bot_started":
        user, timestamp = update.get("user"), update.get("timestamp")
        if not isinstance(user, dict) or type(timestamp) is not int or not 0 <= timestamp <= MAX_USER_ID:
            return None
        user_id = user.get("user_id")
        if type(user_id) is not int or not 0 < user_id <= MAX_USER_ID or user.get("is_bot") is True:
            return None
        # The platform supplies no MID for bot_started.
        return Incoming(user_id, f"start:{user_id}:{timestamp}", "/start")
    if update.get("update_type") != "message_created":
        return None
    message = update.get("message")
    if not isinstance(message, dict):
        return None
    sender, recipient, body = (message.get(k) for k in ("sender", "recipient", "body"))
    if not all(isinstance(part, dict) for part in (sender, recipient, body)):
        return None
    if recipient.get("chat_type") != "dialog" or sender.get("is_bot") is True:
        return None
    user_id, message_id, text = sender.get("user_id"), body.get("mid"), body.get("text")
    if type(user_id) is not int or not 0 < user_id <= MAX_USER_ID:
        return None
    if not isinstance(message_id, str) or not message_id or len(message_id) > 250 or "\x00" in message_id:
        return None
    if not isinstance(text, str):
        text = ""
    return Incoming(user_id, "msg:" + message_id, text.encode("utf-8", "replace").decode().replace("\x00", "").strip()[:TEXT_LIMIT + 1])


def ticket_number(ticket_id: int) -> str:
    return f"ИГ-{ticket_id:06d}"


def queue(db: AsyncSession, user_id: int, body: str, *, operator_only: bool = False) -> None:
    db.add(MaxSupportDelivery(user_id=user_id, body=body, operator_only=operator_only))


async def process(db: AsyncSession, incoming: Incoming, operators: frozenset[int]) -> None:
    # Each MAX MID and its resulting writes are committed together.
    statement = insert(MaxSupportReceipt).values(message_id=incoming.message_id)
    inserted = await db.scalar(statement.on_conflict_do_nothing().returning(MaxSupportReceipt.message_id))
    if inserted is None:
        return
    uid, message = incoming.user_id, incoming.text
    if message == "/id":
        queue(db, uid, f"Ваш MAX ID: {uid}")
        return
    if uid in operators:
        await process_operator(db, uid, message)
        return
    if message.startswith("/"):
        if not message.lower().startswith(("/reply", "/close")):
            queue(db, uid, GREETING)
        return
    if not operators:
        queue(db, uid, "Поддержка пока недоступна. Воспользуйтесь контактами на сайте ИГРУЛИ.")
        return
    if not message or len(message) > TEXT_LIMIT:
        queue(db, uid, f"Пожалуйста, отправьте вопрос текстом, до {TEXT_LIMIT} символов.")
        return
    # Serialize registration for this MAX user, including simultaneous different MIDs.
    await db.execute(select(func.pg_advisory_xact_lock(func.hashtextextended(f"igrulya:max:{uid}", 0))))
    ticket = await db.scalar(
        select(SupportTicket).where(SupportTicket.max_user_id == uid, SupportTicket.status == "open")
        .with_for_update()
    )
    new_ticket = ticket is None
    if new_ticket:
        ticket = SupportTicket(max_user_id=uid, first_message=message, status="open")
        db.add(ticket)
        await db.flush()
    number = ticket_number(ticket.id)
    if new_ticket:
        queue(db, uid, f"Ваше обращение № {number} зарегистрировано. Ответим вам в этом чате.")
    for operator in sorted(operators):
        label = "Новое обращение" if new_ticket else "Новое сообщение в обращении"
        queue(db, operator, f"{label} № {number}\n\n{message}\n\nОтвет: /reply {number} текст",
              operator_only=True)


async def process_operator(db: AsyncSession, uid: int, message: str) -> None:
    command = OPERATOR_COMMAND.fullmatch(message)
    if not command or len(message) > TEXT_LIMIT:
        queue(db, uid, OPERATOR_HELP, operator_only=True)
        return
    action, number, answer = command.groups()
    action = action.lower()
    ticket_id = int(number)
    if not 0 < ticket_id <= MAX_USER_ID or (action == "reply" and not answer) or (action == "close" and answer):
        queue(db, uid, OPERATOR_HELP, operator_only=True)
        return
    ticket = await db.scalar(select(SupportTicket).where(SupportTicket.id == ticket_id).with_for_update())
    if ticket is None or ticket.status != "open":
        queue(db, uid, "Открытое обращение с таким номером не найдено.", operator_only=True)
        return
    reference = ticket_number(ticket.id)
    if action == "close":
        ticket.status = "closed"
        queue(db, ticket.max_user_id, f"Обращение № {reference} закрыто. Если вопрос остался, напишите нам снова.")
        queue(db, uid, f"Обращение № {reference} закрыто.", operator_only=True)
    else:
        queue(db, ticket.max_user_id, f"ИГРУЛЯ · Обращение № {reference}\n\n{answer}")
        queue(db, uid, f"Ответ по обращению № {reference} поставлен в очередь отправки.", operator_only=True)
