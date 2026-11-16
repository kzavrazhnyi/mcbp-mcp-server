"""Shared tool registry: the bridge between LLM tool-calls and the BAS MCBP_AI service.

Each `ToolSpec` is (a) what a caller (backend LLM loop, mcp-server) exposes to a model, and
(b) an async executor that calls `MCBPClient`. The model decides WHICH data to pull and in
what order — that is the 'data flows are driven by the model' design from the requirement.

Descriptions are copied VERBATIM from `backend/app/services/tools.py` — do not edit wording
or key order here without a dedicated task; any change invalidates the provider's prompt cache
(`providers.py` caches the system+tools prefix). New tools go at the END of `TOOLS` only —
`search_catalog` must stay `TOOLS[0]` (`MockProvider` picks `tools[0]`).

This module does NOT import `app.*` or `mcp.*` — it is consumed by both the backend adapter
(`app/services/tools.py`) and the (future) standalone `mcp-server/`.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

from mcbp_core.client import MCBPClient
from mcbp_core.errors import ParameterError

Executor = Callable[[MCBPClient, dict[str, Any]], Awaitable[Any]]

_BOTH_SURFACES = frozenset({"backend", "mcp"})


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    executor: Executor
    read_only: bool = True
    surfaces: frozenset[str] = field(default_factory=lambda: _BOTH_SURFACES)
    description_en: str | None = None

    def validate_arguments(self, arguments: dict[str, Any]) -> None:
        """Raise `ParameterError` naming the missing keys and the accepted ones.

        Executors read required arguments as `a["type"]`, so a model that misspells a parameter
        gets a bare `KeyError`. That escapes as an opaque protocol error whose message is just
        `'type'` — the model cannot tell a wrong name from a broken server, so it does not
        self-correct. Callers validate here BEFORE the executor runs.
        """
        missing = [name for name in self.parameters.get("required", []) if name not in arguments]
        if not missing:
            return
        accepted = ", ".join(self.parameters.get("properties", {})) or "(none)"
        raise ParameterError(
            f"{self.name}: missing required parameter(s): {', '.join(missing)}. "
            f"Accepted parameters: {accepted}",
        )


def _params(properties: dict, required: list[str]) -> dict[str, Any]:
    return {"type": "object", "properties": properties, "required": required}


_PROJECT_REF = {"type": "string",
                "description": "Проєкт як \"ІмяТипу:UUID\" (ІмяТипу — довідник проєктів бази, "
                               "напр. MCBP_Projects; поле `project` з upsert_project); "
                               "\"\" очищає"}


def _extra(a: dict, *names: str) -> dict:
    """Optional newer-module arguments, forwarded only when the model passed them."""
    return {n: a[n] for n in names if a.get(n) is not None}


# --- Executors (kwargs only — the client's parameter order is NOT a contract) ---
async def _search_catalog(c: MCBPClient, a: dict) -> Any:
    return await c.list_catalog(
        type_=a["type"], cursor=a.get("cursor"), limit=a.get("limit", 50),
        q=a.get("q"), fields=a.get("fields"), **_extra(a, "only"),
    )


async def _get_documents(c: MCBPClient, a: dict) -> Any:
    return await c.list_documents(
        type_=a["type"], frm=a.get("from"), to=a.get("to"),
        cursor=a.get("cursor"), limit=a.get("limit", 100),
        filters=a.get("filters"), fields=a.get("fields"),
        orderby=a.get("orderby"), desc=bool(a.get("desc", False)),
        agg=a.get("agg"), groupby=a.get("groupby"), **_extra(a, "q", "only"),
    )


async def _get_schema(c: MCBPClient, a: dict) -> Any:
    return await c.document_schema(type_=a["type"])


# Accounting-register arguments of get_register_balance -> register_balance kwargs. Everything
# else outside type/filters/on stays a dimension filter, as before.
_ACCOUNTING_BALANCE_ARGS = {"table": "table", "from": "date_from", "to": "date_to",
                            "account": "account", "corr_account": "corr_account",
                            "account_dr": "account_dr", "account_cr": "account_cr",
                            "groupby": "groupby", "resources": "resources", "limit": "limit"}

# Rows of an accounting answer when the model sets no limit: six amounts per resource per row.
_ACCOUNTING_DEFAULT_LIMIT = 50


async def _register_balance(c: MCBPClient, a: dict) -> Any:
    # Accept dimensions either nested under "filters" or as top-level keys (besides "type"/"on"
    # and the accounting arguments).
    filters = dict(a.get("filters") or {})
    accounting: dict[str, Any] = {}
    for k, v in a.items():
        if k in ("type", "filters", "on"):
            continue
        if k in _ACCOUNTING_BALANCE_ARGS:
            if v not in (None, "", []):
                accounting[_ACCOUNTING_BALANCE_ARGS[k]] = v
        else:
            filters[k] = v
    # Only for a call that is accounting for sure: a lone table="balance" may target an
    # accumulation register, whose balance rejects `limit`.
    table = accounting.get("table")
    if ("account" in accounting or table not in (None, "balance")) and "limit" not in accounting:
        accounting["limit"] = _ACCOUNTING_DEFAULT_LIMIT
    return await c.register_balance(type_=a["type"], filters=filters, on=a.get("on"),
                                    **accounting)


async def _register_records(c: MCBPClient, a: dict) -> Any:
    return await c.register_records(
        type_=a["type"], date_from=a.get("from"), date_to=a.get("to"),
        filters=a.get("filters"), orderby=a.get("orderby"), desc=bool(a.get("desc", False)),
        limit=a.get("limit", 100), agg=a.get("agg"), groupby=a.get("groupby"),
        **_extra(a, "fields"),
    )


async def _full_text_search(c: MCBPClient, a: dict) -> Any:
    return await c.full_text_search(a["text"], limit=a.get("limit"), metadata=a.get("metadata"))


async def _related_documents(c: MCBPClient, a: dict) -> Any:
    return await c.related_documents(
        kind=a["metadata"], type_=a["type"], object_id=a["id"], documents=a.get("documents"),
        sources=a.get("sources"), limit=a.get("limit"),
    )


async def _get_event_log(c: MCBPClient, a: dict) -> Any:
    return await c.get_event_log(
        levels=a.get("level"), date_from=a.get("from"), date_to=a.get("to"),
        event=a.get("event"), user=a.get("user"), metadata=a.get("metadata"),
        limit=a.get("limit", 50),
    )


async def _filter_catalog(c: MCBPClient, a: dict) -> Any:
    return await c.filter_catalog(
        type_=a["type"], filters=a.get("filters") or {}, orderby=a.get("orderby"),
        desc=bool(a.get("desc", False)), exclude_groups=bool(a.get("exclude_groups", False)),
        limit=a.get("limit", 100), cursor=a.get("cursor"), fields=a.get("fields"),
        agg=a.get("agg"), groupby=a.get("groupby"), **_extra(a, "only"),
    )


async def _list_metadata(c: MCBPClient, a: dict) -> Any:
    return await c.list_readable_metadata(kind=a["metadata"])


async def _describe_metadata(c: MCBPClient, a: dict) -> Any:
    return await c.describe_metadata(
        kind=a["metadata"], type_=a["type"], tabular_section=a.get("tabular_section"),
        q=a.get("q"),
    )


# Tool-layer default for rows per tabular section: a 1.68M-char budget document in one tool
# result is useless to the model; it pages with `offset` using `tabular_section_counts`.
_OBJECT_ROWS_DEFAULT = 200


async def _get_object(c: MCBPClient, a: dict) -> Any:
    return await c.get_object(
        kind=a["metadata"], type_=a["type"], object_id=a["id"], fields=a.get("fields"),
        sections=a.get("tabular_sections"), rows=a.get("rows_limit", _OBJECT_ROWS_DEFAULT),
        offset=a.get("offset"), **_extra(a, "additional", "only"),
    )


async def _health(c: MCBPClient, a: dict) -> Any:
    return await c.health()


async def _write_object(c: MCBPClient, a: dict) -> Any:
    return await c.create_object(
        type_=a["type"], body=a["payload"], key=a.get("key"),
        object_id=a.get("id"), base=a.get("base"),
    )


async def _save_context(c: MCBPClient, a: dict) -> Any:
    return await c.push_ai_context(
        {"conversation_id": a["conversation_id"], "role": a["role"], "content": a["content"]}
    )


async def _patch_object(c: MCBPClient, a: dict) -> Any:
    return await c.patch_object(
        kind=a["metadata"], type_=a["type"], object_id=a["id"], fields=a["fields"],
    )


async def _set_register_record(c: MCBPClient, a: dict) -> Any:
    return await c.set_register_record(type_=a["type"], fields=a["fields"])


async def _set_function_status(c: MCBPClient, a: dict) -> Any:
    return await c.set_function_status(
        function_id=a["function_id"], version=a["version"], status=a["status"],
        date_execution=a.get("date_execution"), disable=a.get("disable"),
    )


async def _upsert_function(c: MCBPClient, a: dict) -> Any:
    return await c.upsert_function(
        a.get("function_id"), description=a.get("description"),
        functions_type=a.get("functions_type"), deletion_mark=a.get("deletion_mark"),
        specification=a.get("specification"), ideas=a.get("ideas"),
        project=a.get("project"), parent_id=a.get("parent_id"), is_folder=a.get("is_folder"),
        documentation=a.get("documentation"),
    )


async def _upsert_idea(c: MCBPClient, a: dict) -> Any:
    return await c.upsert_idea(
        a.get("idea_id"), description=a.get("description"),
        specification=a.get("specification"), deletion_mark=a.get("deletion_mark"),
        project=a.get("project"),
    )


async def _upsert_project(c: MCBPClient, a: dict) -> Any:
    return await c.upsert_project(
        a.get("project_id"), type_=a.get("type"), description=a.get("description"),
        parent_id=a.get("parent_id"), is_folder=a.get("is_folder"),
        deletion_mark=a.get("deletion_mark"),
    )


async def _upsert_bug(c: MCBPClient, a: dict) -> Any:
    return await c.upsert_bug(
        a.get("bug_id"), description=a.get("description"), project=a.get("project"),
        function_id=a.get("function_id"), details=a.get("details"), source=a.get("source"),
        fixed_version=a.get("fixed_version"), deletion_mark=a.get("deletion_mark"),
    )


async def _set_bug_status(c: MCBPClient, a: dict) -> Any:
    return await c.set_bug_status(
        a["bug_id"], status=a["status"], fixed_version=a.get("fixed_version"),
    )


async def _list_function_tasks(c: MCBPClient, a: dict) -> Any:
    return await c.list_function_tasks(a["function_id"], limit=a.get("limit", 50))


async def _get_client_orders(c: MCBPClient, a: dict) -> Any:
    return await c.get_client_orders(a["login"], order_id=a.get("order_id"),
                                     counterparty=a.get("counterparty"))


async def _get_client_bonus(c: MCBPClient, a: dict) -> Any:
    return await c.get_client_bonus(a["login"], counterparty=a.get("counterparty"))


async def _upsert_function_task(c: MCBPClient, a: dict) -> Any:
    return await c.upsert_function_task(
        a["function_id"], a.get("task_id"), description=a.get("description"),
        specification=a.get("specification"), deadline=a.get("deadline"),
        importance=a.get("importance"), executed=a.get("executed"),
        deletion_mark=a.get("deletion_mark"),
    )


async def _exchange_enqueue(c: MCBPClient, a: dict) -> Any:
    return await c.exchange_enqueue(a["base"], metadata=a["metadata"], type_=a["type"],
                                    object_id=a["id"])


async def _exchange_run(c: MCBPClient, a: dict) -> Any:
    return await c.exchange_run(a["base"])


async def _exchange_result(c: MCBPClient, a: dict) -> Any:
    return await c.exchange_result(a["base"], metadata=a["metadata"], type_=a["type"],
                                   object_id=a["id"])


_EXCHANGE_BASE = {"type": "string",
                  "description": "Identifier вузла обміну (елемент довідника "
                                 "MCBP_InformationBases), напр. DemoBASTrade"}
_EXCHANGE_OBJECT_PARAMS = _params(
    {"base": _EXCHANGE_BASE,
     "metadata": {"type": "string", "description": "Вид: catalog, document, ..."},
     "type": {"type": "string", "description": "Ім'я об'єкта метаданих, напр. РеализацияТоваровУслуг"},
     "id": {"type": "string", "description": "UUID наявного об'єкта (Ref.Data)"}},
    ["base", "metadata", "type", "id"],
)
_EXCHANGE_COMMON_UA = (
    "Потрібні ліцензії CyberneticManagement, IntegrationExchange, IntegrationTransformation "
    "(інакше LICENSE_REQUIRED) і право Update на черзі обміну (інакше FORBIDDEN)."
)
_EXCHANGE_COMMON_EN = (
    "Needs the CyberneticManagement, IntegrationExchange and IntegrationTransformation licences "
    "(else LICENSE_REQUIRED) and the Update right on the exchange queue (else FORBIDDEN)."
)


# --- Registry ---
# ORDER MATTERS: MockProvider calls TOOLS[0], so search_catalog must stay first.
# Introspection tools were appended at the end; the "structure first" priority is set in
# SYSTEM_PROMPT instead. health/write_object/save_context were appended at the END too (stage 5)
# — so as not to shift TOOLS[0].
TOOLS: dict[str, ToolSpec] = {
    "search_catalog": ToolSpec(
        "search_catalog",
        "Шукає елементи довідника BAS (контрагенти, товари, користувачі тощо). "
        "Кожен рядок містить ЛИШЕ стандартні поля (Ref, Code, Description, IsFolder, Parent, "
        "DeletionMark) — БЕЗ значень інших реквізитів. `fields` лише ДОДАЄ вказані реквізити до "
        "цього набору (не звужує вибірку); невідоме ім'я поля потрапляє в `unknown_fields` "
        "відповіді, а не в помилку. Порожнє поле у списку НЕ означає, що реквізит порожній у "
        "базі — щоб побачити реальні значення реквізитів одного запису, виклич get_object з "
        "його Ref. Для підрахунку («скільки») НЕ рахуй рядки: використовуй filter_catalog з "
        "agg=[\"count\"] і exclude_groups=true.",
        _params(
            {"type": {"type": "string", "description": "Тип довідника, напр. Контрагенты, Номенклатура"},
             "q": {"type": "string", "description": "Search by name/code; digits also match the code without leading zeros (module ≥ 1.0.41.6)"},
             "fields": {"type": "array", "items": {"type": "string"},
                        "description": "Додаткові реквізити у рядках, напр. [\"Покупатель\",\"КодПоЕДРПОУ\"]"},
             "only": {"type": "boolean", "description": "With fields: return only those columns; unknown name gives 422 (module ≥ 1.0.41.6)"},
             "limit": {"type": "integer", "default": 50},
             "cursor": {"type": "string"}},
            ["type"],
        ),
        _search_catalog,
        description_en=(
            "Searches items of a BAS catalog (counterparties, items, users, etc.). Each row "
            "carries ONLY the standard fields (Ref, Code, Description, IsFolder, Parent, "
            "DeletionMark) — WITHOUT the values of other attributes. `fields` only ADDS the "
            "named attributes to that set (it never narrows the selection); an unknown field "
            "name lands in the response's `unknown_fields`, not in an error. An empty field in "
            "a list row does NOT mean the attribute is empty in the base — to see the real "
            "attribute values of one record, call get_object with its Ref. For counting ('how "
            "many') do NOT count rows: use filter_catalog with agg=[\"count\"] and "
            "exclude_groups=true."
        )),
    "get_documents": ToolSpec(
        "get_documents",
        "Повертає документи BAS заданого типу за період. "
        "`from` ОБОВ'ЯЗКОВИЙ — без нього сервіс відповідає 422. Якщо користувач не назвав "
        "період, бери ЗАВІДОМО ШИРОКИЙ (from=\"2000-01-01\"), а не останній рік: вузьке вікно "
        "мовчки відрізає документи, і «скільки всього» виходить неправильним. "
        "ВАЖЛИВО: за замовчуванням рядки містять лише стандартні поля (Number/Date/Posted/...) — "
        "БЕЗ контрагента й сум і БЕЗ значень інших реквізитів. Щоб відібрати документи "
        "КОНКРЕТНОГО контрагента (чи за іншим посилальним полем), спершу знайди його ref через "
        "search_catalog/filter_catalog, потім передай `filters`, напр. {\"Контрагент\": "
        "\"<uuid>\"} (значення — UUID з Ref.Data; для складеного типу — \"ІмяТипу:UUID\"). Імена "
        "полів бери з describe_metadata, не вгадуй. Presentation («… № 15 від …») — текст, НЕ ключ "
        "фільтра: Number буває з префіксом/нулями. Знайдений документ відкривай get_object "
        "(type=Metadata, id=Data); маючи лише номер — `q` (цифри збігаються без провідних "
        "нулів: \"15\" знайде 00ЕР-000015), звір Date. `fields` лише ДОДАЄ вказані реквізити шапки "
        "до стандартного набору (напр. [\"Контрагент\", \"СуммаДокумента\"]) — не звужує "
        "вибірку; невідоме ім'я поля потрапляє в `unknown_fields` відповіді, а не в помилку. "
        "Для повних даних і "
        "табличних частин (номенклатура) — get_object за Ref.Data рядка. БЕЗ `orderby` порядок "
        "рядків ДОВІЛЬНИЙ (за внутрішнім ідентифікатором), а НЕ хронологічний — визначати "
        "«останній»/«перший» документ без `orderby` НЕ МОЖНА. Щоб отримати останній документ: "
        "orderby=\"Дата\", desc=true, limit=1 — \"Дата\" — типовим ім'ям у російськомовних "
        "конфігураціях, АЛЕ не гарантією (інакше — інше ім'я). Якщо здогад хибний, сервіс відповідає "
        "422 BAD_PARAMETER з РЕАЛЬНИМ ім'ям поля в тексті помилки (напр. \"did you mean "
        "'Дата'?\") — візьми ім'я звідти й повтори виклик, НЕ йди спершу за повним деревом "
        "метаданих. Якщо не підказала — describe_metadata з "
        "q=\"дата\". При заданому `orderby` курсорна пагінація "
        "(`cursor`) не діє. Якщо питання — «скільки»/«на яку суму»/«середнє»/«максимум»/"
        "«мінімум» — використовуй `agg` ЗАМІСТЬ вивантаження рядків і ручного підрахунку: "
        "напр. agg=[\"count\"] або agg=[\"sum:СуммаДокумента\"]. Відповідь тоді має форму "
        "{\"aggregates\":[...]} замість {\"data\":[...]}, і `cursor` з `agg` разом не працюють.",
        _params(
            {"type": {"type": "string", "description": "Тип документа, напр. ЗаказПокупателя"},
             "from": {"type": "string", "description": "Початок періоду YYYY-MM-DD"},
             "to": {"type": "string",
                    "description": "Кінець періоду YYYY-MM-DD; без нього — до кінця часу"},
             "filters": {"type": "object",
                         "description": "{ім'я_поля: значення}; для контрагента — {\"Контрагент\": \"<uuid>\"}"},
             "fields": {"type": "array", "items": {"type": "string"},
                        "description": "Додаткові реквізити шапки у рядках, напр. [\"Контрагент\",\"СуммаДокумента\"]"},
             "orderby": {"type": "string", "description": "Поле сортування, напр. Дата"},
             "desc": {"type": "boolean", "default": False},
             "limit": {"type": "integer", "default": 100},
             "cursor": {"type": "string"},
             "only": {"type": "boolean", "description": "With fields: return only those columns; unknown name gives 422 (module ≥ 1.0.41.6)"},
             "q": {"type": "string",
                   "description": "Search by number; digits match without leading zeros (module ≥ 1.0.41.6)"},
             "agg": {"type": "array", "items": {"type": "string"},
                     "description": "Агрегатні функції замість рядків, напр. [\"count\"], "
                                    "[\"sum:СуммаДокумента\"], [\"sum:Сумма\",\"avg:Сумма\"]. "
                                    "Функції: count, sum, avg, min, max (крім count — поле "
                                    "ОБОВ'ЯЗКОВЕ і числове). Несумісне з `cursor`."},
             "groupby": {"type": "string",
                         "description": "Поле групування для agg, напр. Контрагент — по одній "
                                        "групі на значення поля (напр. «сума по кожному "
                                        "контрагенту»/«топ-N за сумою» з orderby=псевдонім "
                                        "агрегата). Без agg ігнорується."}},
            ["type", "from"],
        ),
        _get_documents,
        description_en=(
            "Returns BAS documents of the given type over a period. Dates in YYYY-MM-DD format. "
            "`from` is REQUIRED — without it the service answers 422. If the user did not name "
            "a period, use a DELIBERATELY WIDE one (from=\"2000-01-01\"), not the last year: a "
            "narrow window silently cuts off documents, and a 'how many total' answer comes out "
            "wrong. IMPORTANT: by default rows carry only the standard fields "
            "(Number/Date/Posted/...) — WITHOUT the counterparty, sums, or the values of other "
            "attributes. To filter documents for a SPECIFIC counterparty (or another reference "
            "field), first find its ref via search_catalog/filter_catalog, then pass `filters`, "
            "e.g. {\"Контрагент\": \"<uuid>\"} (the value is the UUID from Ref.Data; for a "
            "composite type — \"TypeName:UUID\"). Take field names from describe_metadata, "
            "don't guess. A Presentation («… № 15 від …») is display text, NOT a filter key: "
            "Number may be padded/prefixed. Open a found document with get_object (type=Metadata, "
            "id=Data); with only a number use `q` (digits match without leading zeros: \"15\" "
            "finds 00ЕР-000015), check Date. `fields` only ADDS the named header attributes to the standard set "
            "(e.g. [\"Контрагент\", \"СуммаДокумента\"]) — it never narrows the selection; an "
            "unknown field name lands in the response's `unknown_fields`, not in an error. An "
            "empty field in a list row does NOT mean the attribute is empty in the base. For "
            "full data and tabular sections (line items) — get_object using the row's Ref.Data. "
            "WITHOUT `orderby` row order is ARBITRARY (by internal identifier), NOT "
            "chronological — you CANNOT determine the 'latest'/'first' document without "
            "`orderby`. To get the latest document: orderby=\"Дата\", desc=true, limit=1 — "
            "\"Дата\" is the TYPICAL internal date field name in legacy Russian-named "
            "configurations, BUT not a guarantee (in another configuration, e.g. an "
            "English-named one, the field may be called something else). If the guess is wrong, "
            "the service answers 422 BAD_PARAMETER with the REAL field name in the error text "
            "(e.g. \"did you mean 'Дата'?\") — take the name from there and retry, do NOT go "
            "through the full metadata tree first. If it didn't — describe_metadata with q=\"дата\". With `orderby` set, cursor pagination (`cursor`) does not apply. "
            "If the question is 'how many'/'for what total sum'/'average'/'max'/'min' — use "
            "`agg` INSTEAD OF pulling rows and counting by hand: e.g. agg=[\"count\"] or "
            "agg=[\"sum:СуммаДокумента\"]. The response then takes the shape "
            "{\"aggregates\":[...]} instead of {\"data\":[...]}, and `cursor` is incompatible "
            "with `agg`."
        )),
    "get_schema": ToolSpec(
        "get_schema",
        "Повертає СТРУКТУРУ документа: імена полів і їх типи, БЕЗ значень жодного конкретного "
        "запису. Наявність поля тут не каже, заповнене воно чи порожнє — корисно лише щоб "
        "зрозуміти структуру перед читанням/записом.",
        _params({"type": {"type": "string"}}, ["type"]),
        _get_schema,
        description_en=(
            "Returns the document's STRUCTURE: field names and their types, WITHOUT the values "
            "of any specific record. A field being present here does not say whether it is "
            "filled or empty — useful only to understand the structure before reading/writing."
        )),
    "get_register_balance": ToolSpec(
        "get_register_balance",
        "Повертає залишок по регістру накопичення (борг/взаєморозрахунки/залишки складу тощо) "
        "з фільтрами за ВИМІРАМИ регістру. Точні імена вимірів бери з describe_metadata "
        "(вид AccumulationRegisters) — не вгадуй (напр. вимір може зватися Контрагент, а не "
        "counterparty). Значення-посилання (контрагент, організація, номенклатура) передавай "
        "як UUID з Ref.Data. Приклад: {\"type\":\"...\",\"filters\":{\"Контрагент\":\"<uuid>\"}}. "
        "`table` для регістру НАКОПИЧЕННЯ: balance (типово), turnovers (обороти за from/to; для "
        "регістрів обертів лише вони), balance_and_turnovers; `from` обов'язковий, groupby "
        "Period:month тощо. "
        "Регістр БУХГАЛТЕРІЇ (AccountingRegisters, журнал проводок): сальдо/обороти по РАХУНКУ. "
        "`table`: balance (сальдо на дату `on`), turnovers (обороти за from/to), "
        "balance_and_turnovers (сальдо на початок/обороти/сальдо на кінець — ОСВ), "
        "drcr_turnovers (обороти Дт→Кт, кореспонденція); для трьох останніх `from` обов'язковий, "
        "`to` без значення — сьогодні. account=[\"361\"] включає субрахунки. За замовчуванням — "
        "один рядок на рахунок; groupby=[\"ExtDimension1\"] дає розріз за субконто "
        "(`ext_dimension_types` у відповіді каже, що таке ExtDimensionN для кожного рахунку); "
        "для drcr_turnovers субконто в filters/groupby — ExtDimensionDr1..N / ExtDimensionCr1..N. "
        "resources=[\"<основна сума>\"] зменшує відповідь. Самі проводки — get_register_records.",
        _params(
            {"type": {"type": "string",
                      "description": "Ім'я регістру накопичення або бухгалтерії (з list_metadata)"},
             "filters": {"type": "object",
                         "description": "{ім'я_виміру: значення}; посилання — UUID, напр. {\"Контрагент\": \"<uuid>\"}. "
                                        "Для регістру бухгалтерії — вимір або ExtDimension1..N "
                                        "(ExtDimension — будь-яка позиція); для "
                                        "drcr_turnovers — ExtDimensionDr1..N / ExtDimensionCr1..N"},
             "on": {"type": "string",
                    "description": "Дата, СТАНОМ НА яку рахувати залишок, YYYY-MM-DD. Без неї — "
                                   "поточний залишок. Це НЕ фільтр за виміром: сюди йде лише дата "
                                   "(напр. «борг на 01.01.2026» → on=\"2026-01-01\")"},
             "table": {"type": "string",
                       "enum": ["balance", "turnovers", "balance_and_turnovers", "drcr_turnovers"],
                       "description": "Virtual table: balance, turnovers, balance_and_turnovers; drcr_turnovers is accounting-only (accumulation registers: module ≥ 1.0.41.6)"},
             "from": {"type": "string",
                      "description": "Таблиці оборотів: початок періоду YYYY-MM-DD"},
             "to": {"type": "string",
                    "description": "Таблиці оборотів: кінець періоду YYYY-MM-DD"},
             "account": {"type": "array", "items": {"type": "string"},
                         "description": "Коди рахунків (напр. 361) або UUID; субрахунки включено"},
             "corr_account": {"type": "array", "items": {"type": "string"},
                              "description": "Кор. рахунки — лише table=turnovers"},
             "account_dr": {"type": "array", "items": {"type": "string"},
                            "description": "Рахунки Дт — лише table=drcr_turnovers"},
             "account_cr": {"type": "array", "items": {"type": "string"},
                            "description": "Рахунки Кт — лише table=drcr_turnovers"},
             "groupby": {"type": "array", "items": {"type": "string"}, "maxItems": 4,
                         "description": "До 4: ExtDimension1..N, вимір регістру, CorrAccount, "
                                        "Period:day|week|month|quarter|year (не для balance). "
                                        "Рахунок — завжди група"},
             "resources": {"type": "array", "items": {"type": "string"},
                           "description": "Ресурси-суми (за замовчуванням усі числові)"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 1000,
                       "description": "Рядків, 1..1000 (за замовчуванням 50); truncated=true — звузь запит"}},
            ["type"],
        ),
        _register_balance,
        description_en=(
            "Returns the balance of an accumulation register (debt/mutual settlements/warehouse "
            "stock, etc.) filtered by the register's DIMENSIONS. Take exact dimension names from "
            "describe_metadata (kind AccumulationRegisters) — don't guess (e.g. a dimension may "
            "be called Контрагент, not counterparty). Reference values (counterparty, "
            "organization, item) are passed as UUIDs from Ref.Data. Example: "
            "{\"type\":\"...\",\"filters\":{\"Контрагент\":\"<uuid>\"}}. "
            "`table` for an ACCUMULATION register: balance (default), turnovers (over from/to; "
            "turnover-type registers allow only these), balance_and_turnovers; `from` required, "
            "groupby Period:month etc. "
            "ACCOUNTING register (AccountingRegisters, the posting journal): balances/turnovers "
            "per ACCOUNT. `table`: balance (balance at `on`), turnovers (turnovers over "
            "from/to), balance_and_turnovers (opening/turnovers/closing — the trial balance), "
            "drcr_turnovers (Dr→Cr correspondence turnovers); the last three need `from`, a "
            "missing `to` means today. account=[\"361\"] includes subaccounts. By default one "
            "line per account; groupby=[\"ExtDimension1\"] breaks it down by extdimension "
            "(`ext_dimension_types` in the answer names what ExtDimensionN is for each account); "
            "for drcr_turnovers the extdimension keys in filters/groupby are "
            "ExtDimensionDr1..N / ExtDimensionCr1..N. "
            "resources=[\"<main amount>\"] keeps the answer small. Postings themselves — "
            "get_register_records. If the base answers that MCBP_AI is outdated, the "
            "configuration must be updated."
        )),
    "list_metadata": ToolSpec(
        "list_metadata",
        "Структура конфігурації BAS. metadata='all' → перелік об'єктів усіх видів одразу; "
        "metadata=Catalogs|Documents|InformationRegisters|AccumulationRegisters|"
        "AccountingRegisters|ChartsOfAccounts|Enums|Tasks|... → "
        "список об'єктів цього виду (ім'я + синонім, БЕЗ реквізитів і БЕЗ значень). "
        "Працює для будь-якої конфігурації. Виклич, щоб дізнатися реальні імена типів, "
        "замість того щоб їх вгадувати.",
        _params(
            {"metadata": {"type": "string",
                          "description": "Вид метаданих (Catalogs, Documents, InformationRegisters, ...) або 'all'"}},
            ["metadata"],
        ),
        _list_metadata,
        description_en=(
            "BAS configuration structure. metadata='all' → list of objects of every kind at "
            "once; metadata=Catalogs|Documents|InformationRegisters|AccumulationRegisters|"
            "AccountingRegisters|ChartsOfAccounts|Enums|Tasks|... → list of objects of that kind (name + synonym, WITHOUT attributes "
            "and WITHOUT values). Works for any configuration. Call this to learn the real type "
            "names instead of guessing them."
        )),
    "describe_metadata": ToolSpec(
        "describe_metadata",
        "Детальний опис одного об'єкта метаданих у вигляді дерева: реквізити з типами "
        "(для регістрів — виміри/ресурси/реквізити; для перелічень — значення; для регістру "
        "бухгалтерії ще chart_of_accounts, correspondence і query_fields — саме ці імена "
        "(AccountDr, ExtDimensionCr1, <Вимір>Dr) йдуть у filters/groupby). Це "
        "СТРУКТУРА, БЕЗ жодних значень конкретного запису — наявність поля тут не означає, "
        "що воно заповнене чи порожнє в базі. Використовуй, щоб дізнатися ТОЧНІ імена полів "
        "(напр. чи є прапорець Pokupatel/Postavshchik) ПЕРЕД фільтрацією чи читанням даних. Не "
        "вигадуй імена полів — спершу подивись опис. "
        "ТАБЛИЧНІ ЧАСТИНИ за замовчуванням повертаються ЛИШЕ переліком (ім'я, синонім, "
        "кількість реквізитів) — БЕЗ вкладених реквізитів; це НЕ означає, що в них немає "
        "реквізитів. Щоб отримати повний перелік реквізитів КОНКРЕТНОЇ табличної частини, "
        "виклич ще раз із `tabular_section=\"<ім'я з переліку>\"`. "
        "Без `q` відповідь містить ВСІ реквізити шапки (для документа їх може бути 100+, це "
        "великий обсяг) — якщо потрібне лише одне-два поля (напр. статус, дата, контрагент), "
        "передай `q` з підрядком: він шукає і за внутрішнім іменем, і за українським синонімом "
        "(можна писати «статус», навіть не знаючи, що поле зветься СостояниеЗаказа). Якщо `q` "
        "нічого не знайшов — повертається не порожнеча і не повне дерево, а компактний список "
        "усіх наявних імен (`available_names`), щоб уточнити запит.",
        _params(
            {"metadata": {"type": "string",
                          "description": "Вид: Catalogs, Documents, InformationRegisters, ..."},
             "type": {"type": "string",
                      "description": "Ім'я об'єкта, напр. Контрагенты, ЗаказПокупателя, MCBP_StatusFunctions"},
             "tabular_section": {"type": "string",
                                  "description": "Ім'я однієї табличної частини (з попереднього "
                                                 "виклику без цього параметра) — повертає ЛИШЕ "
                                                 "її повний перелік реквізитів"},
             "q": {"type": "string",
                   "description": "Підрядок для звуження реквізитів ШАПКИ (не табличних частин) "
                                  "— шукає за внутрішнім іменем І за українським синонімом, без "
                                  "урахування регістру. Без цього параметра повертається ВЕСЬ "
                                  "(часто великий) перелік реквізитів."}},
            ["metadata", "type"],
        ),
        _describe_metadata,
        description_en=(
            "Detailed description of a single metadata object as a tree: attributes with types "
            "(for registers — dimensions/resources/attributes; for enums — values; for an "
            "accounting register also chart_of_accounts, correspondence and query_fields — "
            "those names (AccountDr, ExtDimensionCr1, <Dimension>Dr) go into filters/groupby). "
            "This is "
            "STRUCTURE, WITHOUT any specific record's values — a field being present here does "
            "not mean it is filled or empty in the base. Use it to learn the EXACT field names "
            "(e.g. whether there is a flag Pokupatel/Postavshchik) BEFORE filtering or reading "
            "data. Don't guess field names — look at the description first. "
            "TABULAR SECTIONS are returned by default as a LIST ONLY (name, synonym, attribute "
            "count) — WITHOUT the nested attributes; this does NOT mean they have no "
            "attributes. To get the full attribute list of a SPECIFIC tabular section, call "
            "again with `tabular_section=\"<name from the list>\"`. "
            "Without `q` the response contains ALL header attributes (a document can have 100+, "
            "a large payload) — if only one or two fields are needed (e.g. status, date, "
            "counterparty), pass `q` with a substring: it searches both the internal name and "
            "the Ukrainian synonym (you can write 'статус' without knowing the field is called "
            "СостояниеЗаказа). If `q` finds nothing — the response is neither empty nor the full "
            "tree, but a compact list of all available names (`available_names`) to refine the "
            "query."
        )),
    "filter_catalog": ToolSpec(
        "filter_catalog",
        "Серверна вибірка елементів довідника з УНІВЕРСАЛЬНИМ фільтром за будь-якими полями "
        "та сортуванням (фільтрація і типізація — на боці BAS, надійно). Кожен рядок містить "
        "ЛИШЕ стандартні поля + те, що явно додано через `fields` — БЕЗ значень інших "
        "реквізитів; порожнє поле у списку НЕ означає, що реквізит порожній у базі. "
        "`filters` — словник {ім'я_поля: значення}, поля бери з `describe_metadata` (реальні "
        "імена, напр. Покупатель, Постачальник, Наименование). Рівність; для рядка зі знаком "
        "% — пошук LIKE. `orderby` — поле сортування (напр. Наименование), `desc` — за спаданням. "
        "`exclude_groups=true` виключає групи-папки. `fields` лише ДОДАЄ реквізити до "
        "стандартного набору (не звужує вибірку); невідоме ім'я поля йде в `unknown_fields` "
        "відповіді, а не в помилку. Щоб побачити реальні значення реквізитів одного запису — "
        "get_object за його Ref. Працює для будь-якої конфігурації. Використовуй це (а не "
        "search_catalog), коли треба відфільтрувати/відсортувати за полем. Якщо питання — "
        "«скільки»/«на яку суму»/«середнє»/«максимум»/«мінімум» — використовуй `agg` ЗАМІСТЬ "
        "вивантаження рядків і ручного підрахунку: напр. agg=[\"count\"] або "
        "agg=[\"sum:Сумма\"]. Відповідь тоді має форму {\"aggregates\":[...]} замість "
        "{\"data\":[...]}. Для «скільки елементів довідника» став agg=[\"count\"] разом з "
        "exclude_groups=true (групи — папки, не елементи); якщо довідник ієрархічний, групи "
        "назви окремо: другий виклик agg=[\"count\"] без exclude_groups, різниця — кількість "
        "груп (напр. «9 контрагентів, ще 3 групи»).",
        _params(
            {"type": {"type": "string", "description": "Тип довідника, напр. Контрагенты"},
             "filters": {"type": "object",
                         "description": "{ім'я_поля: значення}, напр. {\"Покупатель\": true}"},
             "orderby": {"type": "string", "description": "Поле сортування, напр. Наименование"},
             "desc": {"type": "boolean", "default": False},
             "exclude_groups": {"type": "boolean", "default": False},
             "fields": {"type": "array", "items": {"type": "string"},
                        "description": "Додаткові реквізити у рядках, напр. [\"Покупатель\",\"КодПоЕДРПОУ\"]"},
             "only": {"type": "boolean", "description": "With fields: return only those columns; unknown name gives 422 (module ≥ 1.0.41.6)"},
             "limit": {"type": "integer", "default": 100},
             "agg": {"type": "array", "items": {"type": "string"},
                     "description": "Агрегатні функції замість рядків, напр. [\"count\"], "
                                    "[\"sum:Поле\"], [\"sum:Поле\",\"avg:Поле\"]. Функції: count, "
                                    "sum, avg, min, max (крім count — поле ОБОВ'ЯЗКОВЕ і числове). "
                                    "Не рахуй суму/кількість руками по списку рядків — "
                                    "використовуй agg. Несумісне з `cursor`."},
             "groupby": {"type": "string",
                         "description": "Поле групування для agg — по одній групі на значення "
                                        "поля (напр. «скільки контрагентів у кожній групі», "
                                        "«топ-N за сумою» з orderby=псевдонім агрегата). Без agg "
                                        "ігнорується."}},
            ["type"],
        ),
        _filter_catalog,
        description_en=(
            "Server-side selection of catalog items with a UNIVERSAL filter over any fields and "
            "sorting (filtering and typing happen on the BAS side — reliable). Each row carries "
            "ONLY the standard fields plus whatever `fields` explicitly added — WITHOUT the "
            "values of other attributes; an empty field in a list row does NOT mean the "
            "attribute is empty in the base. `filters` — a dict {field_name: value}, take field "
            "names from `describe_metadata` (real names, e.g. Покупатель, Постачальник, "
            "Наименование). Equality; for a string with a % sign — LIKE search. `orderby` — the "
            "sort field (e.g. Наименование), `desc` — descending. `exclude_groups=true` excludes "
            "folder groups. `fields` only ADDS attributes to the standard set (never narrows the "
            "selection); an unknown field name goes into the response's `unknown_fields`, not "
            "into an error. To see the real attribute values of one record — get_object using "
            "its Ref. Works for any configuration. Use this (rather than search_catalog) when "
            "you need to filter/sort by a field. If the question is 'how many'/'for what total "
            "sum'/'average'/'max'/'min' — use `agg` INSTEAD OF pulling rows and counting by "
            "hand: e.g. agg=[\"count\"] or agg=[\"sum:Сумма\"]. The response then takes the "
            "shape {\"aggregates\":[...]} instead of {\"data\":[...]}. For 'how many items of a "
            "catalog' use agg=[\"count\"] together with exclude_groups=true (groups are "
            "folders, not items); if the catalog is hierarchical, report groups separately: a "
            "second call agg=[\"count\"] without exclude_groups, the difference is the number "
            "of groups (e.g. '9 counterparties, plus 3 groups')."
        )),
    "get_object": ToolSpec(
        "get_object",
        "ЄДИНИЙ спосіб отримати РЕАЛЬНІ ЗНАЧЕННЯ реквізитів одного конкретного об'єкта (усі "
        "реквізити + табличні частини). Списки (search_catalog/filter_catalog/get_documents) і "
        "структурні інструменти (describe_metadata/get_schema/list_metadata) НЕ містять значень "
        "реквізитів — не роби висновок «поле порожнє» доти, доки не перевірив саме тут. "
        "Відкриває БУДЬ-ЯКЕ посилання {Presentation, Data, Metadata} з результату — Ref рядка "
        "списку, Recorder/Регистратор, документ у рядку регістру, рядок табличної частини, "
        "реквізит: type=<Metadata>, id=<Data>; metadata=Documents для Recorder чи «… № … від "
        "…», інакше Catalogs (NOT_FOUND — вид Metadata дізнайся з list_metadata/describe_metadata). Presentation — лише текст, НЕ шукай за ним списком. Великі документи: передай `tabular_sections` (імена з "
        "describe_metadata; [] — без табличних частин) і `rows_limit` (типово 200 рядків на "
        "частину); `tabular_section_counts` у відповіді показує повний розмір кожної частини — "
        "решту гортай через `offset`. Додаткові реквізити/відомості приходять разом "
        "з об'єктом (`additional`) — окремо не шукай.",
        _params(
            {"metadata": {"type": "string", "description": "Вид: Catalogs, Documents, Tasks, ..."},
             "type": {"type": "string",
                      "description": "Тип об'єкта, напр. Контрагенты; у посилання — його Metadata"},
             "id": {"type": "string", "description": "UUID: Data посилання (Ref.Data чи інше поле)"},
             "fields": {"type": "array", "items": {"type": "string"},
                        "description": "Лише ці реквізити шапки (стандартні — Ref, Code/Number, "
                                       "Description/Date… — є завжди); без поля — усі"},
             "tabular_sections": {"type": "array", "items": {"type": "string"},
                                  "description": "Лише ці табличні частини; [] — жодної; без "
                                                 "поля — усі"},
             "rows_limit": {"type": "integer", "default": 200, "minimum": 1, "maximum": 1000,
                            "description": "Максимум рядків на кожну табличну частину"},
             "offset": {"type": "integer", "minimum": 0,
                        "description": "Пропустити перші N рядків кожної табличної частини "
                                       "(наступна сторінка)"},
             "only": {"type": "boolean", "description": "With fields: return only those columns; unknown name gives 422 (module ≥ 1.0.41.6)"},
             "additional": {"type": "boolean", "description": "Additional attributes/info: false disables them; with only, shown only if true (module ≥ 1.0.41.6)"}},
            ["metadata", "type", "id"],
        ),
        _get_object,
        description_en=(
            "The ONLY way to get the REAL VALUES of a single specific object's attributes (all "
            "attributes + tabular sections). Lists (search_catalog/filter_catalog/get_documents) "
            "and structure tools (describe_metadata/get_schema/list_metadata) do NOT contain "
            "attribute values — never conclude 'the field is empty' until you've checked here. "
            "Opens ANY reference {Presentation, Data, Metadata} found in a result — a list "
            "row's Ref, Recorder/Регистратор, a document in a register row, a tabular-section "
            "line, an attribute: type=<Metadata>, id=<Data>; metadata=Documents for a Recorder "
            "or a «… № … від …» presentation, else Catalogs (on NOT_FOUND find the kind of Metadata via list_metadata/describe_metadata). Presentation is display text only "
            "— never re-search a list by it. Large documents: pass `tabular_sections` (names "
            "from describe_metadata; [] — no tabular sections) and `rows_limit` (default 200 "
            "rows per section); `tabular_section_counts` in the response shows the full size of "
            "each section — page through the rest with `offset`. Additional attributes/info come with the object "
            "(`additional`) — don't search for them separately."
        )),
    "health": ToolSpec(
        "health",
        "Перевіряє доступність сервісу MCBP_AI (живий пінг BAS). Використовується лише на "
        "поверхнях, де немає окремого health-роута (напр. MCP-клієнт); у backend для цього є "
        "GET /api/v1/system/health.",
        _params({}, []),
        _health,
        read_only=True,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Checks availability of the MCBP_AI service (a live ping to BAS). Used only on "
            "surfaces without a dedicated health route (e.g. an MCP client); the backend has "
            "GET /api/v1/system/health for that instead."
        )),
    "write_object": ToolSpec(
        "write_object",
        "Записує один об'єкт через MCBP Plus і його правила конвертації (потребує розширення "
        "«MCBP Plus» на боці BAS — інакше 501 PLUS_REQUIRED). `payload` — плоский словник "
        "{поле: значення}, BAS сам будує конверт обміну. `key` — ключ обміну: той самий `key` "
        "наступного разу веде на ТОЙ САМИЙ об'єкт (без нього — завжди новий). `id` вказує на "
        "об'єкт, що вже існує в базі. `base` — Identifier іншої бази обміну "
        "(`InformationBase` — застарілий синонім `base`, не використовуй). Посилальний "
        "реквізит (і посилання в рядку табличної частини) — вкладена структура "
        "{\"KEY\": \"<uuid>\", \"CatalogObject_<ІмяТипу>\": {\"Ref\": \"<uuid>\"}} (документ — "
        "`DocumentObject_<ІмяТипу>`), не голий UUID: голий UUID лишає реквізит порожнім.",
        _params(
            {"type": {"type": "string", "description": "Тип об'єкта, напр. Контрагенты"},
             "payload": {"type": "object", "description": "{ім'я_поля: значення}"},
             "key": {"type": "string", "description": "Ключ обміну — той самий ключ = той самий об'єкт"},
             "id": {"type": "string", "description": "UUID вже наявного об'єкта в базі"},
             "base": {"type": "string", "description": "Identifier іншої бази обміну"}},
            ["type", "payload"],
        ),
        _write_object,
        read_only=False,
        description_en=(
            "Writes a single object through MCBP Plus and its conversion rules (requires the "
            "'MCBP Plus' extension on the BAS side — otherwise 501 PLUS_REQUIRED). `payload` is "
            "a flat dict {field: value}; BAS itself builds the exchange envelope. `key` is the "
            "exchange key: the SAME `key` next time leads to the SAME object (without it — "
            "always a new one). `id` points to an object that already exists in the base. "
            "`base` is the Identifier of another exchange base (`InformationBase` is a "
            "deprecated synonym of `base` — don't use it). A reference attribute (also a "
            "reference inside a tabular-section row) is the nested structure "
            "{\"KEY\": \"<uuid>\", \"CatalogObject_<TypeName>\": {\"Ref\": \"<uuid>\"}} (a "
            "document: `DocumentObject_<TypeName>`), not a bare UUID string — a bare UUID leaves "
            "the attribute empty."
        )),
    "save_context": ToolSpec(
        "save_context",
        "Передає повідомлення діалогу в MCBP_AI. УВАГА: на боці BAS це поки скелет — сервіс "
        "відповідає 202 і НІЧОГО не зберігає (персистенції ще немає), тому покладатись на цей "
        "інструмент як на пам'ять розмови не можна.",
        _params(
            {"conversation_id": {"type": "string"},
             "role": {"type": "string", "description": "напр. user, assistant"},
             "content": {"type": "string"}},
            ["conversation_id", "role", "content"],
        ),
        _save_context,
        read_only=False,
        description_en=(
            "Passes a dialogue message to MCBP_AI. WARNING: on the BAS side this is still a "
            "skeleton — the service answers 202 and stores NOTHING (there is no persistence "
            "yet), so this tool cannot be relied on as conversation memory."
        )),
    "patch_object": ToolSpec(
        "patch_object",
        "Нативно записує реквізити шапки і табличні частини об'єкта — БЕЗ MCBP Plus і БЕЗ правила "
        "конвертації (write_object іде через Plus і без правила дає 501 PLUS_REQUIRED/422 "
        "CONVERSION_NOT_CONFIGURED). Змінюються лише названі в `fields` ключі. `id` — UUID "
        "об'єкта (Ref.Data з search_catalog/get_documents), або \"new\" — СТВОРИТИ новий: лише "
        "власні довідники й документи MCBP_* (інші типи створюй через write_object). Значення "
        "шапки: посилання — UUID; СКЛАДЕНЕ посилання (кілька типів, напр. СостояниеЗаказа) — "
        "завжди \"ІмяТипу:UUID\" (типи з describe_metadata); перечислення — ім'я значення; дата — "
        "YYYY-MM-DD[ HH:MM[:SS]]; null/\"\" очищає. Табчастина: масив рядків {колонка: значення} "
        "ЗАМІНЮЄ її ([] очищає), {\"mode\":\"append\",\"rows\":[...]} ДОДАЄ рядки (не "
        "ідемпотентно — після незрозумілого результату не повторюй, перевір get_object). "
        "`IsFolder: true` при створенні — група довідника. Документ: `Posted: true` проводить, "
        "`false` скасовує проведення; без ключа проведений лишається проведеним. "
        "`DeletionMark: true|false` (лише Boolean, інше — BAD_PARAMETER) ставить/знімає позначку "
        "вилучення (SetDeletionMark) після запису в тій самій транзакції; не при створенні; потрібне право "
        "InteractiveSetDeletionMark (інакше FORBIDDEN). Документ: `Posted: true` разом з "
        "`DeletionMark: true` відхиляється; позначка проведеного документа скасовує його "
        "проведення (поведінка платформи). `Ref` змінити не можна. Збій запису/проведення — "
        "422 WRITE_FAILED, нічого не "
        "змінено. Відповідь: старе й нове значення КОЖНОГО зміненого поля (для табчастин — "
        "кількість рядків), `created` і підсумковий `posted` — підтверди результат користувачу "
        "саме за цими даними, не вигадуй.",
        _params(
            {"metadata": {"type": "string", "description": "Вид: Catalogs, Documents, Tasks, ..."},
             "type": {"type": "string", "description": "Тип об'єкта, напр. ЗаказПокупателя"},
             "id": {"type": "string",
                    "description": "UUID об'єкта (Ref.Data зі списку/get_object) або \"new\" "
                                   "для створення (лише MCBP_*)"},
             "fields": {"type": "object",
                        "description": "{поле: значення, табчастина: [{колонка: значення}]}, напр. "
                                       "{\"СостояниеЗаказа\": \"СостоянияЗаказовПокупателей:<uuid>\"}. "
                                       "Лише названі ключі змінюються."}},
            ["metadata", "type", "id", "fields"],
        ),
        _patch_object,
        read_only=False,
        description_en=(
            "Natively writes an object's header attributes and tabular sections — WITHOUT MCBP "
            "Plus and WITHOUT a conversion rule (write_object goes through Plus and without a "
            "rule gives 501 PLUS_REQUIRED/422 CONVERSION_NOT_CONFIGURED). Only the keys named in "
            "`fields` change. `id` is the object's UUID (Ref.Data from search_catalog/"
            "get_documents), or \"new\" to CREATE one: own MCBP_* catalogs and documents only "
            "(create any other type with write_object). Header values: a reference is a UUID; a "
            "COMPOSITE reference (several types, e.g. СостояниеЗаказа) is always "
            "\"TypeName:UUID\" (types from describe_metadata); an enum is its value name; a date "
            "is YYYY-MM-DD[ HH:MM[:SS]]; null/\"\" clears. A tabular section: an array of "
            "{column: value} rows REPLACES it ([] clears it), {\"mode\":\"append\",\"rows\":[...]} "
            "ADDS rows (not idempotent — after an unclear result don't repeat, check with "
            "get_object). `IsFolder: true` on create makes a catalog folder. Documents: "
            "`Posted: true` posts, `false` unposts; without the key a posted document stays "
            "posted. `DeletionMark: true|false` (Boolean only, anything else is BAD_PARAMETER) "
            "sets/clears the deletion mark (SetDeletionMark) after the write, in the same transaction; not "
            "allowed on create; needs the InteractiveSetDeletionMark right (else FORBIDDEN). "
            "Documents: `Posted: true` together with `DeletionMark: true` is rejected; marking "
            "a posted document unposts it (platform behaviour). `Ref` cannot be set. A failed "
            "write/post is 422 WRITE_FAILED "
            "and changes nothing. The response shows old and new of EACH changed field (row "
            "counts for sections), `created` and the final `posted` — confirm the result to the "
            "user from that data, don't make it up."
        )),
    "get_register_records": ToolSpec(
        "get_register_records",
        "ЄДИНИЙ спосіб прочитати РЯДКИ регістру відомостей (InformationRegisters) — на відміну "
        "від get_register_balance (даного регістру НАКОПИЧЕННЯ і завжди ОБЧИСЛЕНОГО залишку), "
        "регістр відомостей не має Ref, тож search_catalog/filter_catalog/get_documents/"
        "get_object і курсорна пагінація до нього НЕ дістають — тільки цей інструмент. Працює "
        "і для регістру накопичення — тоді повертає СИРІ рухи (кожен запис руху), а НЕ "
        "обчислений залишок (для залишку — get_register_balance). "
        "`from`/`to` (YYYY-MM-DD) — ОБИДВА необов'язкові: відсутній `from` — відкрита нижня "
        "межа, відсутній `to` — відкрита верхня; якщо регістр НЕперіодичний, а `from`/`to` "
        "все ж передані — 422 BAD_PARAMETER. `filters` — {ім'я_поля: значення} за будь-яким "
        "виміром/ресурсом/реквізитом (і стандартними: приймається як внутрішня назва "
        "конфігурації, так і англійський аліас — Period/Recorder/Active/LineNumber/RecordType; "
        "українських назв НЕ існує, синоніми лише для показу); значення-"
        "посилання — UUID з Ref.Data; рядок зі знаком % — LIKE. `orderby`/`desc` — сортування; "
        "невідоме поле у filters чи orderby — 422 BAD_PARAMETER з переліком реальних полів. "
        "БЕЗ `orderby` періодичний регістр сервер сортує сам за Period СПАДНО (найновіші "
        "першими) — щоб отримати ОСТАННІЙ запис, досить limit=1 (або явно orderby=\"Period\", "
        "desc=true, limit=1). Курсорної пагінації НЕМАЄ (немає Ref, немає стабільного ключа) "
        "— `truncated: true` у відповіді означає «звузь фільтр», а НЕ «візьми наступну "
        "сторінку». Спершу list_metadata/describe_metadata, щоб дізнатись точні імена полів. "
        "Для підсумків/порівнянь/план-факту — ЗАВЖДИ `agg` (+`groupby`), ніколи не тягни сирі "
        "рядки, щоб скласти їх самому. Приклад: agg=[\"sum:*\"], groupby=[\"<вимір статті>\","
        "\"<вимір сценарію>\"] → один рядок на статтю×сценарій. `Period:month|quarter|year` "
        "групує за періодом. Відповідь тоді — {\"aggregates\":[...]} замість {\"data\":[...]}; "
        "неактивні рухи не враховуються; у регістрі залишків групи розділені за RecordType "
        "(прихід/витрата окремо, `record_type_split: true`). "
        "Регістр БУХГАЛТЕРІЇ: рядки — проводки (AccountDr/AccountCr, ExtDimensionDr1.., суми); "
        "`from` (або filters.Recorder) ОБОВ'ЯЗКОВИЙ; filters.AccountDr=\"361\" бере й субрахунки; "
        "filters.Account / filters.ExtDimension — будь-яка сторона / будь-яка позиція. Підсумки "
        "по рахунку — get_register_balance table=turnovers, а НЕ agg по проводках (agg групує "
        "за точним рахунком, без згортання в рахунок-батько).",
        _params(
            {"type": {"type": "string",
                      "description": "Ім'я регістру відомостей, накопичення або бухгалтерії (з list_metadata)"},
             "from": {"type": "string",
                      "description": "Початок періоду YYYY-MM-DD (необов'язково; для регістру "
                                     "бухгалтерії — обов'язково, або filters.Recorder)"},
             "to": {"type": "string", "description": "Кінець періоду YYYY-MM-DD (необов'язково)"},
             "filters": {"type": "object",
                         "description": "{ім'я_поля: значення}; посилання — UUID, напр. {\"Контрагент\": \"<uuid>\"}"},
             "orderby": {"type": "string", "description": "Поле сортування, напр. Period"},
             "desc": {"type": "boolean", "default": False},
             "limit": {"type": "integer", "default": 100,
                       "description": "Рядків (з agg — груп), 1..1000"},
             "agg": {"type": "array", "items": {"type": "string"},
                     "description": "Агрегати замість рядків: count, sum:<Поле>, avg/min/max:<Поле> "
                                    "(поле числове); sum:* — сума всіх числових ресурсів. Напр. "
                                    "[\"sum:*\",\"count\"]. З agg `orderby` — псевдонім агрегата "
                                    "(sum_<Поле>, count) або поле групування"},
             "groupby": {"type": "array", "items": {"type": "string"},
                         "description": "До 4 полів групування для agg: вимір/реквізит "
                                        "(напр. Статья) або Period:day|week|month|quarter|year. "
                                        "Без agg — 422"},
             "fields": {"type": "array", "items": {"type": "string"},
                        "description": "Return only these columns plus key ones; unknown name gives 422 (module ≥ 1.0.41.6)"}},
            ["type"],
        ),
        _register_records,
        description_en=(
            "The ONLY way to read the ROWS of an information register (InformationRegisters) — "
            "unlike get_register_balance (which is for the ACCUMULATION register and always the "
            "COMPUTED balance), an information register has no Ref, so "
            "search_catalog/filter_catalog/get_documents/get_object and cursor pagination "
            "cannot reach it — only this tool can. Also works for accumulation registers — then "
            "it returns RAW movements (each movement record), NOT the computed balance (for the "
            "balance — get_register_balance). "
            "`from`/`to` (YYYY-MM-DD) are BOTH optional: no `from` means an open lower bound, no "
            "`to` means an open upper bound; if the register is NOT periodic and `from`/`to` are "
            "passed anyway — 422 BAD_PARAMETER. `filters` — {field_name: value} over any "
            "dimension/resource/attribute (including standard ones: accepts either the internal "
            "configuration name or the English alias — Period/Recorder/Active/LineNumber/"
            "RecordType; there are NO Ukrainian names for these, synonyms are display-only); a "
            "reference value is a UUID from Ref.Data; a string with a % sign is LIKE. "
            "`orderby`/`desc` — sorting; an unknown field in filters or orderby — 422 "
            "BAD_PARAMETER with a list of the real field names. WITHOUT `orderby` a periodic "
            "register is sorted by the server itself by Period DESCENDING (newest first) — to "
            "get the LATEST record, limit=1 is enough (or explicitly orderby=\"Period\", "
            "desc=true, limit=1). There is NO cursor pagination (no Ref, no stable key) — "
            "`truncated: true` in the response means 'narrow the filter', NOT 'fetch the next "
            "page'. Call list_metadata/describe_metadata first to learn the exact field names. "
            "For totals/compare/plan-vs-fact — ALWAYS `agg` (+`groupby`), never pull raw rows and "
            "add them up. Example: agg=[\"sum:*\"], groupby=[\"<item dimension>\",\"<scenario "
            "dimension>\"] → one row per item×scenario. `Period:month|quarter|year` buckets by "
            "period. The response is then {\"aggregates\":[...]} instead of {\"data\":[...]}; "
            "inactive movements are excluded; on a balance register the groups are split by "
            "RecordType (receipt/expense separately, `record_type_split: true`). Raw rows only to "
            "inspect individual movements. "
            "ACCOUNTING register: rows are postings (AccountDr/AccountCr, ExtDimensionDr1.., "
            "amounts); `from` (or filters.Recorder) is REQUIRED; filters.AccountDr=\"361\" takes "
            "subaccounts too; filters.Account / filters.ExtDimension match either side / any "
            "position. Totals per account — get_register_balance table=turnovers, NOT agg over "
            "postings (agg groups by the exact account, no roll-up to the parent account)."
        )),
    "get_related_documents": ToolSpec(
        "get_related_documents",
        "Де використовується об'єкт: документи (і записи регістрів), що посилаються на нього. "
        "metadata/type/id — як у get_object. found_in — поле/регістр; `truncated`/`failed_sources` — "
        "звузь `documents`/`sources`. (модуль ≥ 1.0.41.6)",
        _params(
            {"metadata": {"type": "string", "description": "Kind: Catalogs, Documents, ..."},
             "type": {"type": "string", "description": "Object type name"},
             "id": {"type": "string", "description": "Object UUID (Ref.Data)"},
             "documents": {"type": "array", "items": {"type": "string"},
                           "description": "Scan only these document types (module ≥ 1.0.41.6)"},
             "sources": {"type": "string", "enum": ["documents", "registers", "all"],
                         "description": "Where to look, default all (module ≥ 1.0.41.6)"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 50}},
            ["metadata", "type", "id"],
        ),
        _related_documents,
        description_en=(
            "Where an object is used: documents (and register records) that reference it. "
            "metadata/type/id as in get_object. Rows: type, ref, number, date, deleted, found_in "
            "(field/register); `truncated`, `failed_sources` — narrow `documents`/`sources`. "
            "(module ≥ 1.0.41.6)"
        )),
    "full_text_search": ToolSpec(
        "full_text_search",
        "Повнотекстовий пошук по всій базі через платформений індекс: першим, коли користувач "
        "дав довільний текст і тип невідомий; знайдені ref відкривай get_object. (модуль ≥ 1.0.41.6)",
        _params(
            {"text": {"type": "string", "description": "Text to find in the full-text index"},
             "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 20},
             "metadata": {"type": "array", "items": {"type": "string"},
                          "description": "Restrict to full metadata names, e.g. Catalog.X, Document.Y"}},
            ["text"],
        ),
        _full_text_search,
        description_en=(
            "Free-text search across the whole infobase via the platform full-text index; use it "
            "first when the user gives arbitrary text and the type is unknown; follow returned "
            "refs with get_object. (module ≥ 1.0.41.6)"
        )),
    "set_function_status": ToolSpec(
        "set_function_status",
        "Встановлює стан функції MCBP у трекері підтримки: один запис регістра "
        "MCBP_StatusFunctions на елемент довідника MCBP_Functions (лише останній стан, без "
        "історії). `function_id` — UUID елемента MCBP_Functions (Ref.Data зі search_catalog). "
        "`status` — Waiting або Done; інше — BAD_PARAMETER з переліком допустимих. `version` — "
        "до 12 символів. `date_execution` — YYYY-MM-DD (зберігається лише дата), \"\" очищає; "
        "не передане поле `date_execution`/`disable` лишається як було. Той самий виклик удруге "
        "нічого не змінює (`changed: false`). Невідома функція — NOT_FOUND; база без цього "
        "регістра — NOT_CONFIGURED; немає права зміни регістра — FORBIDDEN.",
        _params(
            {"function_id": {"type": "string",
                             "description": "UUID елемента довідника MCBP_Functions"},
             "version": {"type": "string", "description": "Версія, до 12 символів"},
             "status": {"type": "string", "enum": ["Waiting", "Done"]},
             "date_execution": {"type": "string",
                                "description": "YYYY-MM-DD; \"\" очищає дату"},
             "disable": {"type": "boolean"}},
            ["function_id", "version", "status"],
        ),
        _set_function_status,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Sets the support-tracker state of one MCBP function: the single "
            "MCBP_StatusFunctions register record of an MCBP_Functions catalog item (latest "
            "state only, no history). `function_id` is the MCBP_Functions item UUID (Ref.Data "
            "from search_catalog). `status` is Waiting or Done; anything else is BAD_PARAMETER "
            "listing the allowed names. `version` is at most 12 characters. `date_execution` is "
            "YYYY-MM-DD (only the date is stored), \"\" clears it; an omitted "
            "`date_execution`/`disable` keeps its stored value. Repeating the same call changes "
            "nothing (`changed: false`). Unknown function -> NOT_FOUND; a base without this "
            "register -> NOT_CONFIGURED; no update right on the register -> FORBIDDEN."
        )),
    "upsert_function": ToolSpec(
        "upsert_function",
        "Створює або змінює елемент довідника MCBP_Functions напряму, БЕЗ правил конвертації "
        "MCBP Plus (write_object для цього довідника не працює). Без `function_id` — новий "
        "елемент (`description` обов'язковий; кожен виклик створює ще один); з `function_id` "
        "(UUID, Ref.Data зі search_catalog) — зміна лише переданих полів. `functions_type` — "
        "ім'я значення перелічення реквізиту FunctionsType (список — describe_metadata або "
        "текст BAD_PARAMETER), \"\" очищає. `deletion_mark: true` ставить позначку вилучення — "
        "так прибирають тестовий елемент. `specification` — ТЗ функції: що саме вона має робити "
        "(поведінка, вхідні дані, результат, обмеження), а не повтор назви; текст пишеться в ідею "
        "першого рядка табличної частини Ideas (ідея створюється, якщо її немає), \"\" очищає "
        "текст. `ideas` — ПОВНИЙ упорядкований список UUID елементів MCBP_Ideas для рядків "
        "Ideas: рядки замінюються цілком, [] очищає, дублікати відкидаються, невідомий UUID — "
        "NOT_FOUND з його назвою; спершу застосовуються `ideas`, потім `specification` змінює "
        "ідею НОВОГО першого рядка. `project` — \"ІмяТипу:UUID\" елемента довідника проєктів, "
        "\"\" очищає; `parent_id` — UUID групи (\"\" — верхній рівень); `is_folder: true` лише "
        "при створенні — група; `documentation` — документація, \"\" очищає. "
        "Та сама зміна удруге нічого не змінює "
        "(`changed: false`). Невідомий `function_id` — NOT_FOUND; база без довідника — "
        "NOT_CONFIGURED; немає права додавання/зміни — FORBIDDEN.",
        _params(
            {"function_id": {"type": "string",
                             "description": "UUID елемента MCBP_Functions; без нього — створення"},
             "description": {"type": "string",
                             "description": "Найменування, не довше за DescriptionLength довідника; обов'язкове при створенні"},
             "functions_type": {"type": "string",
                                "description": "Ім'я значення перелічення FunctionsType; \"\" очищає"},
             "deletion_mark": {"type": "boolean"},
             "specification": {"type": "string",
                               "description": "ТЗ: що функція має робити (поведінка, дані, результат), не повтор назви; \"\" очищає"},
             "ideas": {"type": "array", "items": {"type": "string"},
                       "description": "Повний упорядкований список UUID елементів MCBP_Ideas (рядки Ideas замінюються); [] очищає"},
             "project": _PROJECT_REF,
             "parent_id": {"type": "string",
                           "description": "UUID групи MCBP_Functions; \"\" — верхній рівень"},
             "is_folder": {"type": "boolean",
                           "description": "Лише при створенні: true створює групу"},
             "documentation": {"type": "string",
                               "description": "Документація функції; \"\" очищає"}},
            [],
        ),
        _upsert_function,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Creates or updates one MCBP_Functions catalog item natively, WITHOUT MCBP Plus "
            "conversion rules (write_object cannot write this catalog). No `function_id` -> a "
            "new item (`description` required; every such call creates another one); with "
            "`function_id` (UUID, Ref.Data from search_catalog) -> only the passed fields "
            "change. `functions_type` is a value name of the FunctionsType enumeration "
            "attribute (list via describe_metadata or the BAD_PARAMETER text), \"\" clears it. "
            "`deletion_mark: true` sets the deletion mark - that is how a probe item is cleaned "
            "up. `specification` is the function's spec: write what it must do (behaviour, "
            "inputs, result, constraints), not a repeat of its name; it is stored in the idea of "
            "the first Ideas row (created when there is none), \"\" clears the text. "
            "`ideas` is the FULL ordered list of MCBP_Ideas item UUIDs for the Ideas rows: the "
            "rows are replaced, [] clears them, duplicates are dropped, an unknown UUID -> "
            "NOT_FOUND naming it; `ideas` is applied first, then `specification` edits the idea "
            "of the NEW first row. `project` is \"TypeName:UUID\" of a project catalog item "
            "(TypeName = a project catalog of the base, e.g. MCBP_Projects; the `project` field "
            "of upsert_project), \"\" clears it, an unknown project -> NOT_FOUND. `parent_id` is "
            "a folder UUID of MCBP_Functions, \"\" moves the item to the top level; an item, the "
            "item itself or its descendant -> BAD_PARAMETER. `is_folder: true` (create only) "
            "creates a folder. `documentation` is the function's documentation text, \"\" clears "
            "it. A field not applicable to a folder/item -> BAD_PARAMETER. "
            "Repeating the same change changes nothing (`changed: false`). Unknown "
            "`function_id` -> NOT_FOUND; a base without the catalog (or, when `specification` "
            "is given, without the ideas catalog) -> NOT_CONFIGURED; no insert/update right "
            "-> FORBIDDEN."
        )),
    "upsert_idea": ToolSpec(
        "upsert_idea",
        "Створює або змінює елемент довідника MCBP_Ideas (ідея) напряму, БЕЗ правил "
        "конвертації MCBP Plus. Без `idea_id` — нова ідея (`description` обов'язковий; кожен "
        "виклик створює ще одну); з `idea_id` (UUID) — зміна лише переданих полів. "
        "`specification` — текст ідеї (що і навіщо), \"\" очищає. `deletion_mark: true` ставить "
        "позначку вилучення. Дата зміни ставиться автоматично. Щоб прив'язати ідею до функції — "
        "upsert_function з `ideas`. `project` — \"ІмяТипу:UUID\" елемента довідника проєктів, "
        "\"\" очищає. Та сама зміна удруге нічого не змінює (`changed: false`). "
        "Невідомий `idea_id` — NOT_FOUND; база без довідника — NOT_CONFIGURED; немає права "
        "додавання/зміни — FORBIDDEN.",
        _params(
            {"idea_id": {"type": "string",
                         "description": "UUID елемента MCBP_Ideas; без нього — створення"},
             "description": {"type": "string",
                             "description": "Найменування ідеї, не довше за DescriptionLength довідника; обов'язкове при створенні"},
             "specification": {"type": "string",
                               "description": "Текст ідеї: що і навіщо; \"\" очищає"},
             "deletion_mark": {"type": "boolean"},
             "project": _PROJECT_REF},
            [],
        ),
        _upsert_idea,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Creates or updates one MCBP_Ideas catalog item (an idea) natively, WITHOUT MCBP "
            "Plus conversion rules. No `idea_id` -> a new idea (`description` required; every "
            "such call creates another one); with `idea_id` (UUID) -> only the passed fields "
            "change. `specification` is the idea text (what and why), \"\" clears it. "
            "`deletion_mark: true` sets the deletion mark. The modification date is set "
            "automatically. To link an idea to a function use upsert_function with `ideas`. "
            "`project` is \"TypeName:UUID\" of a project catalog item (TypeName = a project "
            "catalog of the base, e.g. MCBP_Projects), \"\" clears it, an unknown project -> "
            "NOT_FOUND. "
            "Repeating the same change changes nothing (`changed: false`). Unknown `idea_id` -> "
            "NOT_FOUND; a base without the catalog -> NOT_CONFIGURED; no insert/update right -> "
            "FORBIDDEN."
        )),
    "upsert_project": ToolSpec(
        "upsert_project",
        "Створює або змінює елемент довідника проєктів (тип реквізиту Project у MCBP_Functions, "
        "MCBP_Bugs, MCBP_Ideas — з метаданих бази, напр. MCBP_Projects) напряму. "
        "Без `project_id` — новий елемент (`type` і `description` обов'язкові; кожен виклик "
        "створює ще один); з `project_id` (UUID) — зміна лише переданих полів, `type` потрібен "
        "лише коли UUID є в кількох довідниках. `parent_id` — UUID групи того самого довідника, "
        "\"\" — верхній рівень; `is_folder: true` лише при створенні — група. Поле `project` "
        "відповіді (\"ІмяТипу:UUID\") передається як `project` в upsert_function, upsert_idea, "
        "upsert_bug. Та сама зміна удруге нічого не змінює (`changed: false`). Невідомий "
        "`project_id` — NOT_FOUND; невідомий `type` — BAD_PARAMETER з переліком; база без "
        "довідників проєктів — NOT_CONFIGURED; немає права додавання/зміни — FORBIDDEN.",
        _params(
            {"type": {"type": "string",
                      "description": "Довідник проєктів (напр. MCBP_Projects або Catalog.X); "
                                     "обов'язковий при створенні"},
             "project_id": {"type": "string",
                            "description": "UUID елемента; без нього — створення"},
             "description": {"type": "string",
                             "description": "Найменування; обов'язкове при створенні"},
             "parent_id": {"type": "string",
                           "description": "UUID групи того самого довідника; \"\" — верхній рівень"},
             "is_folder": {"type": "boolean",
                           "description": "Лише при створенні: true створює групу"},
             "deletion_mark": {"type": "boolean"}},
            [],
        ),
        _upsert_project,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Creates or updates one item of a project catalog (a catalog type of the `Project` "
            "attribute of MCBP_Functions, MCBP_Bugs and MCBP_Ideas, read from the base metadata, "
            "e.g. MCBP_Projects) natively. No `project_id` -> a new item (`type` "
            "and `description` required; every such call creates another one); with "
            "`project_id` (UUID) -> only the passed fields change, and `type` is needed only when "
            "the UUID exists in several project catalogs. `parent_id` is a folder UUID of the "
            "same catalog, \"\" moves the item to the top level; `is_folder: true` (create only) "
            "creates a folder. The `project` field of the response (\"TypeName:UUID\") is the "
            "value to pass as `project` to upsert_function, upsert_idea and upsert_bug. "
            "Repeating the same change changes nothing (`changed: false`). Unknown `project_id` "
            "-> NOT_FOUND; unknown `type` -> BAD_PARAMETER listing the types; a base without "
            "project catalogs -> NOT_CONFIGURED; no insert/update right -> FORBIDDEN."
        )),
    "upsert_bug": ToolSpec(
        "upsert_bug",
        "Створює або змінює елемент довідника MCBP_Bugs (помилка) напряму. Без `bug_id` — нова "
        "помилка (`description` обов'язковий; кожен виклик створює ще одну; статус — перше "
        "значення перелічення, автор — поточний користувач); з `bug_id` (UUID) — зміна лише "
        "переданих полів. `project` — \"ІмяТипу:UUID\" елемента довідника проєктів; "
        "`function_id` — UUID елемента MCBP_Functions; `details` — опис відтворення, `source` — "
        "звідки помилка, `fixed_version` — версія виправлення; \"\" очищає кожне з них. Статус "
        "змінює лише set_bug_status. Та сама зміна удруге нічого не змінює (`changed: false`). "
        "Невідомий `bug_id`, проєкт або функція — NOT_FOUND; база без довідника або реквізиту — "
        "NOT_CONFIGURED; немає права додавання/зміни — FORBIDDEN.",
        _params(
            {"bug_id": {"type": "string",
                        "description": "UUID елемента MCBP_Bugs; без нього — створення"},
             "description": {"type": "string",
                             "description": "Найменування помилки; обов'язкове при створенні"},
             "project": _PROJECT_REF,
             "function_id": {"type": "string",
                             "description": "UUID елемента MCBP_Functions; \"\" очищає"},
             "details": {"type": "string", "description": "Деталі / кроки; \"\" очищає"},
             "source": {"type": "string", "description": "Джерело; \"\" очищає"},
             "fixed_version": {"type": "string",
                               "description": "Версія виправлення; \"\" очищає"},
             "deletion_mark": {"type": "boolean"}},
            [],
        ),
        _upsert_bug,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Creates or updates one MCBP_Bugs catalog item (a bug) natively. No `bug_id` -> a "
            "new bug (`description` required; every such call creates another one; the status "
            "starts at the first enum value and the author is the current user); with `bug_id` "
            "(UUID) -> only the passed fields change. `project` is \"TypeName:UUID\" of a "
            "project catalog item (TypeName = a project catalog of the base, e.g. "
            "MCBP_Projects); `function_id` is an MCBP_Functions item UUID; `details` holds the "
            "reproduction details, `source` where the bug came from, `fixed_version` the version "
            "that fixes it; \"\" clears each of them. The status changes only through "
            "set_bug_status. Repeating the same change changes nothing (`changed: false`). "
            "Unknown `bug_id`, project or function -> NOT_FOUND; a base without the catalog or "
            "the attribute -> NOT_CONFIGURED; no insert/update right -> FORBIDDEN."
        )),
    "set_bug_status": ToolSpec(
        "set_bug_status",
        "Встановлює статус елемента довідника MCBP_Bugs. `bug_id` — UUID помилки; `status` — "
        "ім'я значення перелічення реквізиту Status (New, Confirmed, Fixed, Verified, Rejected; "
        "без урахування регістру; інше — BAD_PARAMETER з переліком); `fixed_version` — версія "
        "виправлення, \"\" очищає, не передане лишається як було. Той самий виклик удруге "
        "нічого не змінює (`changed: false`). Невідома помилка — NOT_FOUND; база без "
        "перелічення — NOT_CONFIGURED; немає права зміни — FORBIDDEN.",
        _params(
            {"bug_id": {"type": "string", "description": "UUID елемента MCBP_Bugs"},
             "status": {"type": "string",
                        "enum": ["New", "Confirmed", "Fixed", "Verified", "Rejected"]},
             "fixed_version": {"type": "string",
                               "description": "Версія виправлення; \"\" очищає"}},
            ["bug_id", "status"],
        ),
        _set_bug_status,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Sets the status of one MCBP_Bugs catalog item. `bug_id` is the bug UUID; `status` "
            "is a value name of the Status attribute's enumeration (New, Confirmed, Fixed, "
            "Verified, Rejected; case-insensitive; anything else -> BAD_PARAMETER listing the "
            "names); `fixed_version` is the version that fixes it, \"\" clears it, an omitted "
            "one keeps its stored value. Repeating the same call changes nothing "
            "(`changed: false`). Unknown bug -> NOT_FOUND; a base without the enumeration -> "
            "NOT_CONFIGURED; no update right -> FORBIDDEN."
        )),
    "get_event_log": ToolSpec(
        "get_event_log",
        "Читає журнал реєстрації бази (лише читання) з правами ПОТОЧНОГО користувача: немає "
        "права «Журнал реєстрації» — FORBIDDEN (адміністратор має його надати). Для питань "
        "«які були помилки», «хто змінював об'єкт», «чому не записалось». `level` — масив з "
        "error/warning/information/note; без нього — error і warning. `from`/`to` "
        "(YYYY-MM-DD) — без них останні 24 години; не більше 31 дня і `to` не раніше `from`, "
        "інакше BAD_PARAMETER. `event` — точна назва події (напр. _$Data$_.Update) або префікс "
        "із * у кінці (_$Data$_.*). `user` — ім'я користувача. `metadata` — повне ім'я "
        "об'єкта метаданих (Catalog.<Ім'я>, Document.<Ім'я>; невідоме — NOT_FOUND). Найновіші "
        "першими, `limit` до 50; `truncated: true` — звузь період, рівні чи подію.",
        _params(
            {"level": {"type": "array",
                       "items": {"type": "string",
                                 "enum": ["error", "warning", "information", "note"]},
                       "description": "Рівні подій; за замовчуванням [\"error\", \"warning\"]"},
             "from": {"type": "string", "description": "Початок періоду YYYY-MM-DD (необов'язково)"},
             "to": {"type": "string", "description": "Кінець періоду YYYY-MM-DD (необов'язково)"},
             "event": {"type": "string",
                       "description": "Точна назва події або префікс із * у кінці"},
             "user": {"type": "string", "description": "Ім'я користувача бази"},
             "metadata": {"type": "string",
                          "description": "Повне ім'я об'єкта метаданих, напр. Catalog.<Ім'я>"},
             "limit": {"type": "integer", "default": 50, "maximum": 50}},
            [],
        ),
        _get_event_log,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Reads the base's event log (read-only) under the CURRENT user's rights: without "
            "the EventLog right -> FORBIDDEN (an administrator must grant it). For questions "
            "like 'what errors happened', 'who changed this object', 'why did it not save'. "
            "`level` is an array of error/warning/information/note; omitted -> error and "
            "warning. `from`/`to` (YYYY-MM-DD) - omitted -> the last 24 hours; at most 31 days "
            "and `to` not before `from`, otherwise BAD_PARAMETER. `event` is an exact event "
            "name (e.g. _$Data$_.Update) or a prefix ending in * (_$Data$_.*). `user` is a user "
            "name. `metadata` is a full metadata object name (Catalog.<Name>, Document.<Name>; "
            "unknown -> NOT_FOUND). Newest first, `limit` up to 50; `truncated: true` -> narrow "
            "the period, levels or event."
        )),
    "list_function_tasks": ToolSpec(
        "list_function_tasks",
        "Список задач трекера (задачі виконавця), предметом яких є елемент довідника "
        "MCBP_Functions, з правами поточного користувача. `function_id` — UUID елемента "
        "MCBP_Functions (Ref.Data зі search_catalog). Найновіші першими, `limit` до 50. "
        "Невідома функція — NOT_FOUND; база без об'єкта задач — NOT_CONFIGURED; немає права "
        "читання — FORBIDDEN.",
        _params(
            {"function_id": {"type": "string", "description": "UUID елемента MCBP_Functions"},
             "limit": {"type": "integer", "default": 50, "maximum": 50}},
            ["function_id"],
        ),
        _list_function_tasks,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Lists the tracker tasks (performer tasks) whose subject is one MCBP_Functions "
            "catalog item, under the current user's rights. `function_id` is the MCBP_Functions "
            "item UUID (Ref.Data from search_catalog). Newest first, `limit` up to 50. Unknown "
            "function -> NOT_FOUND; a base without a task object -> NOT_CONFIGURED; no read "
            "right -> FORBIDDEN."
        )),
    "upsert_function_task": ToolSpec(
        "upsert_function_task",
        "Створює або змінює задачу трекера (задачу виконавця) функції MCBP_Functions напряму. "
        "`function_id` — UUID функції. Без `task_id` — нова задача (`description` "
        "обов'язковий; автор — поточний користувач, виконавець лишається порожнім, важливість "
        "за замовчуванням — звичайна); з `task_id` (UUID задачі цієї функції) — зміна лише "
        "переданих полів. `specification` — опис задачі, `deadline` — "
        "YYYY-MM-DD або YYYY-MM-DDTHH:MM, `importance` — ім'я значення перелічення важливості; "
        "\"\" очищає кожне з них. `executed: true` позначає задачу виконаною (задача "
        "бізнес-процесу — TASK_IN_BUSINESS_PROCESS). `deletion_mark: true` ставить позначку "
        "вилучення. Та сама зміна удруге нічого не змінює (`changed: false`). Невідома функція "
        "або задача іншої функції — NOT_FOUND; база без об'єкта задач — NOT_CONFIGURED; немає "
        "права — FORBIDDEN; задача заблокована — LOCKED.",
        _params(
            {"function_id": {"type": "string", "description": "UUID елемента MCBP_Functions"},
             "task_id": {"type": "string",
                         "description": "UUID задачі цієї функції; без нього — створення"},
             "description": {"type": "string",
                             "description": "Назва задачі; обов'язкова при створенні"},
             "specification": {"type": "string",
                               "description": "Опис задачі; \"\" очищає"},
             "deadline": {"type": "string",
                          "description": "Термін YYYY-MM-DD або YYYY-MM-DDTHH:MM; \"\" очищає"},
             "importance": {"type": "string",
                            "description": "Ім'я значення перелічення важливості; \"\" очищає"},
             "executed": {"type": "boolean"},
             "deletion_mark": {"type": "boolean"}},
            ["function_id"],
        ),
        _upsert_function_task,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Creates or updates one tracker task (performer task) of an MCBP_Functions item "
            "natively. `function_id` is the function UUID. No `task_id` -> a new task "
            "(`description` required; author = the current user, executor stays empty, "
            "importance defaults to the plain value); with `task_id` (UUID of a task of THIS "
            "function) -> only the passed fields change. "
            "`specification` is the task text, `deadline` is YYYY-MM-DD or YYYY-MM-DDTHH:MM, "
            "`importance` is a value name of the importance enumeration; \"\" clears each of "
            "them. `executed: true` marks the task done (a business-process task -> "
            "TASK_IN_BUSINESS_PROCESS). `deletion_mark: true` sets the deletion mark. Repeating "
            "the same change changes nothing (`changed: false`). Unknown function, or a task of "
            "another function -> NOT_FOUND; a base without a task object -> NOT_CONFIGURED; no "
            "right -> FORBIDDEN; locked -> LOCKED."
        )),
    "set_register_record": ToolSpec(
        "set_register_record",
        "Створює або змінює ОДИН запис регістра відомостей напряму, БЕЗ MCBP Plus (лише upsert, "
        "видалення немає). `fields` — плоский {поле: значення}: ключ запису — УСІ виміри "
        "регістра плюс `Period` для періодичного (неповний ключ — BAD_PARAMETER); решта полів — "
        "ресурси/реквізити, змінюються лише передані. Посилання — UUID (Ref.Data), для "
        "складеного типу — \"ІмяМетаданих:UUID\"; перелік — ім'я значення; null очищає. Імена "
        "полів — з describe_metadata. Регістр, підпорядкований реєстратору, — BAD_PARAMETER. "
        "Відповідь: `created` і `changed` (старе/нове) — підтверди результат саме за ними.",
        _params(
            {"type": {"type": "string",
                      "description": "Ім'я регістру відомостей (з list_metadata)"},
             "fields": {"type": "object",
                        "description": "{поле: значення}: усі виміри (+ Period) і ресурси/"
                                       "реквізити, що змінюються"}},
            ["type", "fields"],
        ),
        _set_register_record,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Creates or updates ONE information-register record natively, WITHOUT MCBP Plus "
            "(upsert only, no delete). `fields` is a flat {field: value}: the record key is ALL "
            "dimensions of the register plus `Period` for a periodic one (incomplete key -> "
            "BAD_PARAMETER); other fields are resources/attributes and only the passed ones "
            "change. A reference is a UUID (Ref.Data), for a composite type \"MetadataName:UUID\"; "
            "an enum is the value name (e.g. \"Active\"); null clears. Field names come from "
            "describe_metadata. A recorder-subordinate register -> BAD_PARAMETER. The response "
            "has `created` and `changed` (old/new) — confirm the result to the user from those."
        )),
    "get_client_orders": ToolSpec(
        "get_client_orders",
        "Замовлення покупця підтвердженого клієнта (лише читання) з правами поточного "
        "користувача. `login` — телефон або e-mail клієнта. Без `order_id` — до 50 найновіших "
        "замовлень без рядків: номер, дата, сума, валюта, стан, проведено, сплачено (`paid`), "
        "до сплати (`to_pay`); null — у документа немає такого реквізиту. `closed`: true — "
        "замовлення завершене/закрите в BAS, false — ні, null — база не дає це визначити. "
        "З `order_id` (UUID "
        "замовлення зі списку) — одне замовлення з товарами `items`. Необов'язковий "
        "`counterparty` (UUID) звужує до одного з дозволених контрагентів клієнта; їхні id — у "
        "полі `counterparties` списку без фільтра; чужий UUID — NOT_FOUND. Логін невідомий, не "
        "підтверджений або без дозволеного контрагента — NOT_CONFIRMED; порожній логін чи "
        "`order_id` не UUID — BAD_PARAMETER; замовлення не цього клієнта — NOT_FOUND; база без "
        "документа замовлення — NOT_CONFIGURED; немає права читання — FORBIDDEN.",
        _params(
            {"login": {"type": "string", "description": "Телефон або e-mail клієнта"},
             "order_id": {"type": "string",
                          "description": "UUID замовлення зі списку; без нього — список"},
             "counterparty": {"type": "string",
                              "description": "Необов'язково: UUID дозволеного контрагента "
                                             "клієнта (з `counterparties` списку без "
                                             "фільтра); чужий — NOT_FOUND"}},
            ["login"],
        ),
        _get_client_orders,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Sales orders of a confirmed client (read-only) under the current user's rights. "
            "`login` is the client's phone or e-mail. Without `order_id` -> up to 50 newest "
            "orders without lines: number, date, amount, currency, state, posted, `paid`, "
            "`to_pay`; null means the document has no such attribute. `closed`: true = the "
            "order is finished/closed in BAS, false = not, null = the base has no way to tell. "
            "With `order_id` (an "
            "order UUID from the list) -> one order with its `items`. Optional `counterparty` "
            "(UUID) narrows to one of the client's allowed counterparties; their ids come from "
            "the `counterparties` envelope of the unfiltered list; a foreign UUID -> NOT_FOUND. "
            "Unknown, unconfirmed "
            "login or no allowed counterparty -> NOT_CONFIRMED; blank login or non-UUID "
            "`order_id` -> BAD_PARAMETER; an order of another client -> NOT_FOUND; a base "
            "without an order document -> NOT_CONFIGURED; no read right -> FORBIDDEN."
        )),
    "get_client_bonus": ToolSpec(
        "get_client_bonus",
        "Бонусні бали підтвердженого клієнта (лише читання, лише сума) з правами поточного "
        "користувача. `login` — телефон або e-mail клієнта. Відповідь: `balance` (залишок), "
        "`accrued` (нараховано), `unit` — завжди \"points\" (бали, не гроші). null у `balance`/"
        "`accrued` — у цій базі немає даних про бонуси (немає регістра, права читання чи "
        "виміру клієнта), це не помилка; клієнт без нарахувань — 0. Необов'язковий "
        "`counterparty` (UUID) звужує до одного з дозволених контрагентів клієнта (їхні id — у "
        "полі `counterparties` get_client_orders); чужий UUID — NOT_FOUND. Логін невідомий, не "
        "підтверджений або без дозволеного контрагента — NOT_CONFIRMED; порожній логін чи "
        "`counterparty` не UUID — BAD_PARAMETER; база без довідників клієнтів — NOT_CONFIGURED.",
        _params(
            {"login": {"type": "string", "description": "Телефон або e-mail клієнта"},
             "counterparty": {"type": "string",
                              "description": "Необов'язково: UUID дозволеного контрагента "
                                             "клієнта; чужий — NOT_FOUND"}},
            ["login"],
        ),
        _get_client_bonus,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Bonus points of a confirmed client (read-only, sum only) under the current user's "
            "rights. `login` is the client's phone or e-mail. Returns `balance`, `accrued` and "
            "`unit`, which is always \"points\" (bonus points, not money). null in `balance`/"
            "`accrued` means no bonus data in this base (no register, no read right or no client "
            "dimension) and is not an error; a client with no records -> 0. Optional "
            "`counterparty` (UUID) narrows to one of the client's allowed counterparties (ids "
            "from the `counterparties` envelope of get_client_orders); a foreign UUID -> "
            "NOT_FOUND. Unknown, unconfirmed login or no allowed counterparty -> NOT_CONFIRMED; "
            "blank login or non-UUID `counterparty` -> BAD_PARAMETER; a base without the client "
            "login catalogs -> NOT_CONFIGURED."
        )),
    "exchange_enqueue": ToolSpec(
        "exchange_enqueue",
        "Крок 1 з 3 тестового обміну (exchange_enqueue -> exchange_run -> exchange_result): "
        "ставить ОДИН наявний об'єкт у чергу обміну з вузлом `base` за його правилом реєстрації "
        "«Manually». Нічого ще не відправляє. Відповідь {\"queued\": true}. BAD_PARAMETER — "
        "немає поля або `id` не UUID; NOT_FOUND — немає вузла чи об'єкта; NOT_CONFIGURED — для "
        "цього типу й вузла немає правила реєстрації Manually; CONDITION_FAILED — об'єкт не "
        "проходить умову виконання правила. " + _EXCHANGE_COMMON_UA,
        _EXCHANGE_OBJECT_PARAMS,
        _exchange_enqueue,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Step 1 of 3 of a test exchange (exchange_enqueue -> exchange_run -> "
            "exchange_result): puts ONE existing object into the exchange queue of node `base` "
            "through the node's \"Manually\" registration rule. Sends nothing yet. Returns "
            "{\"queued\": true}. BAD_PARAMETER -> a missing field or `id` not a UUID; NOT_FOUND "
            "-> no such node or object; NOT_CONFIGURED -> no Manually registration rule for "
            "this type and node; CONDITION_FAILED -> the object fails the rule's execution "
            "condition. " + _EXCHANGE_COMMON_EN
        )),
    "exchange_run": ToolSpec(
        "exchange_run",
        "Крок 2 з 3: запускає обмін з вузлом `base` зараз і відправляє дані в іншу базу. "
        "Відправляє ВСІ необроблені рядки черги цього вузла, а не лише щойно поставлений об'єкт "
        "(залежні об'єкти, поставлені раніше, теж підуть). Відповідь {\"ok\": true} означає лише "
        "те, що обмін виконано; що сталося з об'єктом — дивись exchange_result. "
        + _EXCHANGE_COMMON_UA,
        _params({"base": _EXCHANGE_BASE}, ["base"]),
        _exchange_run,
        read_only=False,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Step 2 of 3: runs the exchange with node `base` now and sends data to the other "
            "base. It flushes the node's WHOLE queue — every unprocessed row, not just the object "
            "you just enqueued (dependent objects queued earlier go too). {\"ok\": true} only "
            "means the exchange ran; check what happened to the object with exchange_result. "
            + _EXCHANGE_COMMON_EN
        )),
    "exchange_result": ToolSpec(
        "exchange_result",
        "Крок 3 з 3 (лише читання, нічого не змінює): що сталося з одним об'єктом в обміні з "
        "вузлом `base`. `queue` — рядки черги цього об'єкта й вузла, найновіші першими: "
        "`processed: true` — передано, `receiver_id` — id об'єкта в базі-одержувачі; "
        "`processed: false` з непорожнім `result` — помилка передачі (тут і помилки "
        "конвертації) — передай її текст користувачу дослівно. `exchange` — рядок "
        "MCBP_DataExchange {key, information, exchangedata}, коли об'єкт зіставлено, інакше "
        "null. NOT_FOUND — для цього об'єкта й вузла нічого не ставили в чергу й не "
        "обмінювали. " + _EXCHANGE_COMMON_UA,
        _EXCHANGE_OBJECT_PARAMS,
        _exchange_result,
        surfaces=frozenset({"mcp"}),
        description_en=(
            "Step 3 of 3 (read-only, changes nothing): what happened to one object in the "
            "exchange with node `base`. `queue` holds the queue rows of that object and node, "
            "newest first: `processed: true` -> delivered, `receiver_id` is the object's id in "
            "the receiving base; `processed: false` with a non-empty `result` -> the transfer "
            "failed and `result` is the error text (conversion errors appear here) — report it "
            "to the user verbatim. `exchange` is the MCBP_DataExchange row {key, information, "
            "exchangedata} when the object is matched, else null. NOT_FOUND -> nothing was "
            "queued or exchanged for that object and node. " + _EXCHANGE_COMMON_EN
        )),
}


def tool_specs(
    allowed: list[str] | None = None, *, surface: str | None = None, include_write: bool = False,
) -> list[ToolSpec]:
    """Registry order is preserved. `surface` filters by `spec.surfaces` membership;
    `include_write=False` (default) drops every `read_only=False` tool."""
    items = TOOLS.values() if allowed is None else (TOOLS[n] for n in allowed if n in TOOLS)
    result = []
    for spec in items:
        if surface is not None and surface not in spec.surfaces:
            continue
        if not include_write and not spec.read_only:
            continue
        result.append(spec)
    return result
