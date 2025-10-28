import re
from typing import Annotated, Any, List, Optional, Sequence, TypedDict

from dotenv import load_dotenv
from langchain_core.messages import AIMessage, BaseMessage, SystemMessage
from langchain_core.tools import BaseTool, tool
from langgraph.checkpoint.memory import InMemorySaver
from langgraph.graph import END, StateGraph, add_messages
from langgraph.prebuilt import ToolNode

from src.common.llm_model import LLM
from src.common.Schemas.product_schemas import ItemOrder, Order
from src.common.vector_store import vector_store
from src.db.CRUD import (
    get_all_products,
    get_product_price,
    get_products_by_name,
)
from src.settings.config import AGENT_PROMPT

load_dotenv()


class AgentState(TypedDict):
    messages: Annotated[Sequence[BaseMessage], add_messages]

from typing import Optional, Literal, Dict

Segment = Literal['HORECA', 'RETAIL', 'FASTFOOD']

# База порога: 'pre_discount' — проверяем бесплатную доставку по сумме ДО скидки.
SEGMENT_RULES: Dict[Segment, Dict[str, object]] = {
    'HORECA': {
        'freeDeliveryThreshold': 15000,       # бесплатно от 15000
        'paidDeliveryCost': 1500,             # иначе 1500
        'thresholdBase': 'pre_discount',
        'deliveryPolicy': 'paid_or_free',     # доставка доступна всегда (оплачиваем/бесплатно)
    },
    'RETAIL': {
        'freeDeliveryThreshold': 15000,
        'paidDeliveryCost': 1500,
        'thresholdBase': 'pre_discount',
        'deliveryPolicy': 'paid_or_free',
    },
    'FASTFOOD': {
        'freeDeliveryThreshold': 30000,       # бесплатно от 30000
        'paidDeliveryCost': None,             # платной доставки НЕТ
        'thresholdBase': 'pre_discount',
        'deliveryPolicy': 'free_only_or_pickup',  # <30000 — только самовывоз
    },
}


@tool  # type: ignore
def add(a: int, b: int) -> int:
    """Add two integers together."""
    return a + b


# @tool  # type: ignore
# def check_phone_number(phone_number: str) -> Optional[str]:
#     """
#     Проверяет и возвращает нормализованный формат: +7XXXXXXXXXX
#     Если номер некорректен — возвращает None.
#     """
#     # Удаляем все символы кроме цифр и +
#     cleaned_number = re.sub(r"[^\d+]", "", phone_number)
#
#     # Преобразуем к формату +7XXXXXXXXXX
#     if cleaned_number.startswith("+7"):
#         number = cleaned_number[2:]
#     elif cleaned_number.startswith("8"):
#         number = cleaned_number[1:]
#     else:
#         return None
#
#     if len(number) == 10 and number.isdigit():
#         return f"+7{number}"
#     return None


def parse_service_info(block: str) -> dict:
    """
    Разобрать 'Служебную информацию' и вернуть поля:
    {fio, point, discount, category, user_message}.
    Работает с рус/англ подписями. Игнорирует регистр и пробелы.
    """
    import re
    def pick(*labels: str) -> Optional[str]:
        rx = re.compile(rf"(?:{'|'.join(labels)})\s*:\s*(.+)", re.IGNORECASE)
        m = rx.search(block or "")
        return m.group(1).strip() if m else None

    fio = pick("ФИО","FIO","Name")
    point = pick("Точка","Point","Store")
    discount = pick("Скидка","Discount")
    category = pick("Категория","Category","Сегмент","Segment")
    # Пользовательский запрос часто в конце
    user_message = None
    m = re.search(r"Пользовательский\s+запрос\s*:\s*(.+)", block or "", re.IGNORECASE | re.DOTALL)
    if m:
        user_message = m.group(1).strip()
    return {
        "fio": fio,
        "point": point,
        "discount": discount,
        "category": category,
        "user_message": user_message
    }


def _norm_segment(s: Optional[str]) -> Segment:
    v = (s or '').strip().lower()
    if any(a in v for a in ('horeca', 'хорека', 'horeka')): return 'HORECA'
    if any(a in v for a in ('retail', 'ритейл')): return 'RETAIL'
    if any(a in v for a in ('fast food','fast-food','fastfood','фастфуд','фаст фуд','фатсуд')): return 'FASTFOOD'
    return 'RETAIL'


def _parse_discount(discount_str: Optional[str]) -> int:
    if not discount_str: return 0
    s = discount_str.replace(',', '.').replace('%','').strip()
    try: n = float(s)
    except: return 0
    return max(0, min(100, int(round(n))))


def _calc_totals(total_products: int, segment_str: Optional[str], discount_str: Optional[str]) -> dict:
    """
    Без времени и дней недели:
    - HORECA/RETAIL: доставка всегда доступна; бесплатно от 15000, иначе 1500.
    - FASTFOOD: доставка доступна ТОЛЬКО если base >= 30000 (и бесплатна); иначе только самовывоз.
    """
    seg = _norm_segment(segment_str)
    rules = SEGMENT_RULES[seg]

    total_raw = max(0, int(total_products))
    disc_percent = _parse_discount(discount_str)
    disc_value = int(total_raw * disc_percent / 100)
    total_after = max(0, total_raw - disc_value)

    threshold_base = rules['thresholdBase']
    base = total_raw if threshold_base == 'pre_discount' else total_after

    policy = rules['deliveryPolicy']
    free_threshold = int(rules['freeDeliveryThreshold'])

    if policy == 'paid_or_free':
        delivery_available = True
        delivery_cost = 0 if base >= free_threshold else int(rules['paidDeliveryCost'])
    else:
        # FASTFOOD: только бесплатная доставка от 30000; иначе доставка недоступна (самовывоз)
        delivery_available = base >= free_threshold
        delivery_cost = 0 if delivery_available else None

    grand_total_if_delivery = total_after + (delivery_cost or 0)

    return {
        'segment': seg,
        'discount_percent': disc_percent,
        'total_products_raw': total_raw,
        'total_products_after_discount': total_after,
        'free_delivery_threshold': free_threshold,
        'delivery_available': bool(delivery_available),
        'delivery_cost': delivery_cost,            # None => доставки нет (самовывоз)
        'grand_total_if_delivery': grand_total_if_delivery,
        'policy': policy,
    }

@tool  # type: ignore
def find_product_in_vector_store(product_name: str) -> Any:
    """Find similar products in vector store."""
    db_search_result = get_products_by_name(product_name.lower())
    if not db_search_result:
        return vector_store.search(product_name)
    return db_search_result


@tool  # type: ignore
def get_current_price_for_product(product_name: str, address: str) -> Any:
    """Get current price for product by name and pharmacy address."""
    product_price = get_product_price(product_name)
    return product_price


@tool  # type: ignore
def finalize_order_from_message(
    service_block: str,
    delivery_address: Optional[str],
    items: List[ItemOrder],
    pickup: bool = False
) -> str:
    """
    Парсит служебный блок, считает скидку/доставку по сегменту (с учётом сегментных правил),
    и возвращает Готовый текст заказа строго по шаблону.
    Для Fast Food при сумме < 30000 доставка недоступна — автоматически будет самовывоз.
    В воскресенье и/или после дедлайна приёма — доставка недоступна (самовывоз).
    """
    info = parse_service_info(service_block)
    client_name = info.get("fio") or "Клиент"
    segment = info.get("category")
    discount = info.get("discount")

    # 1) Счёт строк и сумма товаров
    lines: List[str] = []
    total_products = 0
    for i, it in enumerate(items, start=1):
        price = int(round(float(it.price)))
        qty = int(it.quantity)
        line_sum = price * qty
        total_products += line_sum
        lines.append(
            f"№{i}: {it.name}\n"
            f"Цена: {price} тг/шт.\n"
            f"Количество: {qty} шт.\n"
            f"Сумма: {line_sum} тг"
        )

    # 2) Сегмент/скидка/доставка
    meta = _calc_totals(total_products, segment, discount)
    total_after = meta['total_products_after_discount']

    # Доступность доставки по правилам + времени/дню:
    delivery_possible = bool(meta['delivery_available']) and (meta['delivery_cost'] is not None)

    # Если пользователь НЕ просил самовывоз, но доставка недоступна — переводим на самовывоз
    effective_pickup = pickup or (not delivery_possible)

    if effective_pickup:
        delivery_cost = 0
        delivery_field = "самовывоз"
        grand_total = total_after
        pickup_suffix = "\nT3ZnQr82v1"
    else:
        delivery_cost = int(meta['delivery_cost'] or 0)
        delivery_field = "бесплатно" if delivery_cost == 0 else f"{delivery_cost} тг"
        grand_total = total_after + delivery_cost
        pickup_suffix = ""

    # 3) Формируем строго по шаблону
    header = [
        "Ваш Заказ:",
        f"ФИО: {client_name}",
    ]
    if not effective_pickup:
        header.append(f"Адрес доставки: {delivery_address or ''}")

    body = lines + [
        f"Стоимость продуктов: {total_after} тг",
        f"Доставка: {delivery_field}",
        f"Итого к оплате: {grand_total} тг",
        "Дополнительная информация: *добавь комментарий по поводу доставки*",
        "Ваш заказ принят ботом, если вам был присвоен и отправлен номер заказа. Если нет номера заказа, свяжитесь с менеджером по телефонному номеру:",
        "+77056250550",
        "❗Для подтверждения заказа обязательно нажмите на кнопку \"ОТПРАВИТЬ ЗАКАЗ\" после данного сообщения👇❗",
        "V5R2Sn15n4" + pickup_suffix,
    ]
    return "\n".join(header + body)


@tool(parse_docstring=True, args_schema=Order)  # type: ignore
def create_order(
    client_name: str,
    delivery_address: str,
    items: List[ItemOrder],
    # segment: Optional[str] = None,      # << ДОБАВЛЕНО
    # discount: Optional[str] = None,     # << ДОБАВЛЕНО
) -> str:
    """
    Сформировать текст заказа по шаблону (строгий формат).
    Сумма позиции = цена * количество (целые тг).
    Доставка и итог считаются в соответствии с сегментом и скидкой.
    """
    # 1) Строки заказа + сумма по товарам
    lines: List[str] = []
    total_products = 0
    counter = 1
    for it in items:
        price = int(round(float(it.price)))
        qty = int(it.quantity)
        line_sum = price * qty
        total_products += line_sum
        lines.append(
            f"№{counter}: {it.name}\n"
            f"Цена: {price} тг/шт.\n"
            f"Количество: {qty} шт.\n"
            f"Сумма: {line_sum} тг"
        )
        counter += 1

    # 2) Сегмент/Скидка — расчёт доставки и итога
    meta = _calc_totals(total_products, segment, discount)
    total_after = meta['total_products_after_discount']
    delivery_cost = meta['delivery_cost']
    grand_total = meta['grand_total']

    # 3) Финальный блочный вывод строго по шаблону
    # ВНИМАНИЕ: поле "Доставка:" должно содержать ТОЛЬКО состояние (число или 'бесплатно')
    delivery_field = "бесплатно" if delivery_cost == 0 else f"{delivery_cost} тг"

    result = [
        "Ваш Заказ:",
        f"ФИО: {client_name}",
        f"Адрес доставки: {delivery_address}",
        *lines,
        f"Стоимость продуктов: {total_after} тг",
        f"Доставка: {delivery_field}",
        f"Итого к оплате: {grand_total} тг",
        "Дополнительная информация: *добавь комментарий по поводу доставки*",
        "Ваш заказ принят ботом, если вам был присвоен и отправлен номер заказа. Если нет номера заказа, свяжитесь с менеджером по телефонному номеру:",
        "+77056250550",
        "❗Для подтверждения заказа обязательно нажмите на кнопку \"ОТПРАВИТЬ ЗАКАЗ\" после данного сообщения👇❗",
        "V5R2Sn15n4",
    ]
    return "\n".join(result)



tools: List[BaseTool] = [
    add,
    finalize_order_from_message,
    find_product_in_vector_store,
    get_current_price_for_product,
    parse_service_info,
    # check_phone_number,
    create_order,
]
tool_node = ToolNode(tools)

llm = LLM.bind_tools(tools)


def model_call(state: AgentState) -> AgentState:
    system_prompt = SystemMessage(content=AGENT_PROMPT)
    response = llm.invoke([system_prompt] + list(state["messages"]))
    return {"messages": [response]}


def should_continue(state: AgentState) -> str:
    messages = state["messages"]
    last_message = messages[-1]

    if isinstance(last_message, AIMessage) and last_message.tool_calls:
        return "continue"
    return "end"


graph = StateGraph(AgentState)

graph.add_node("agent", model_call)
graph.add_node("tools", tool_node)
graph.set_entry_point("agent")

graph.add_conditional_edges(
    "agent",
    should_continue,
    {
        "continue": "tools",
        "end": END,
    },
)

graph.add_edge("tools", "agent")

agent = graph.compile(checkpointer=InMemorySaver(), debug=True)
