from app.domain.classifier import (
    DocumentKind,
    classify_document,
    is_supported_employment_contract,
)
from app.domain.models import ParsedDocument, TextBlock


def _document(*paragraphs: str) -> ParsedDocument:
    return ParsedDocument(
        filename="document.docx",
        blocks=[TextBlock(block_id=f"p{i}", text=text) for i, text in enumerate(paragraphs)],
    )


LABOR_WITH_NDA_SECTION = _document(
    "Трудовой договор № 7",
    "Общество с ограниченной ответственностью, именуемое в дальнейшем «Работодатель», "
    "и гражданин, именуемый в дальнейшем «Работник», заключили настоящий договор.",
    "1. Предмет договора",
    "1.1 Работодатель принимает Работника на должность инженера.",
    "1.2 Место работы: г. Москва, ул. Ленина, д. 1.",
    "2. Оплата труда",
    "2.1 Должностной оклад составляет 90 000 рублей в месяц.",
    "3. Режим рабочего времени",
    "3.1 Работнику устанавливается пятидневная рабочая неделя.",
    "3.2 Ежегодный оплачиваемый отпуск составляет 28 календарных дней.",
    "4. Конфиденциальность",
    "4.1 Работник обязуется не разглашать конфиденциальную информацию Работодателя.",
    "4.2 Обязанность сохранять коммерческую тайну действует и после прекращения договора.",
    "4.3 При увольнении Работник возвращает все носители конфиденциальной информации.",
    "4.4 За разглашение сведений Работник несёт ответственность.",
)

NDA_WITH_UNUSUAL_HEADER = _document(
    "Соглашение о порядке обмена сведениями по проекту «Север»",
    "ООО «Альфа» (далее — Передающая сторона) и ООО «Бета» (далее — Получающая сторона) "
    "заключили настоящее соглашение о нижеследующем.",
    "1. Предмет соглашения",
    "1.1 Получающая сторона обязуется не разглашать сведения, полученные от Передающей "
    "стороны, и использовать их только для оценки проекта.",
    "2. Сведения",
    "2.1 К конфиденциальной информации относятся технические и финансовые данные проекта.",
    "2.2 Не являются конфиденциальными сведения, ставшие общедоступными не по вине "
    "Получающей стороны.",
    "3. Срок",
    "3.1 Срок сохранения конфиденциальности — три года после прекращения соглашения.",
    "3.2 По окончании срока Получающая сторона возвращает или уничтожает носители.",
)

MUTUAL_NDA_BETWEEN_CUSTOMER_AND_CONTRACTOR = _document(
    "Соглашение",
    "Заказчик и Исполнитель, далее вместе — Стороны, заключили соглашение о нижеследующем.",
    "1.1 Стороны обязуются обеспечивать конфиденциальность информации, которой они "
    "обмениваются при подготовке договора оказания услуг.",
    "1.2 Каждая сторона, получающая информацию, не разглашает её третьим лицам.",
    "1.3 Обязательства действуют пять лет после прекращения соглашения.",
    "1.4 Информация может быть раскрыта по требованию суда или иного органа.",
)

SERVICES_WITH_CONFIDENTIALITY_CLAUSE = _document(
    "Договор возмездного оказания услуг № 15",
    "Заказчик и Исполнитель заключили настоящий договор.",
    "1. Предмет договора",
    "1.1 Исполнитель обязуется оказать Заказчику консультационные услуги, а Заказчик "
    "обязуется оплатить их.",
    "2. Стоимость",
    "2.1 Стоимость услуг составляет 100 000 рублей.",
    "2.2 Оказание услуг подтверждается актом сдачи-приемки.",
    "3. Конфиденциальность",
    "3.1 Стороны не разглашают конфиденциальную информацию друг друга.",
)

EMPLOYMENT_AND_NDA_IN_ONE = _document(
    "Трудовой договор и соглашение о неразглашении",
    "Работодатель и Работник заключили настоящий документ.",
    "1. Предмет",
    "1.1 Работодатель принимает Работника на должность аналитика.",
    "1.2 Работник обязуется не разглашать конфиденциальную информацию Работодателя.",
    "2. Оплата труда",
    "2.1 Должностной оклад составляет 70 000 рублей.",
    "2.2 Ежегодный оплачиваемый отпуск — 28 календарных дней.",
    "3. Конфиденциальность",
    "3.1 Конфиденциальной информацией являются сведения о клиентах.",
    "3.2 Обязанность не разглашать сведения действует три года после прекращения договора.",
    "3.3 При увольнении Работник возвращает и уничтожает носители информации.",
    "3.4 Сведения могут быть раскрыты по требованию суда.",
    "3.5 Не являются конфиденциальными общедоступные сведения.",
)


def test_accepts_standard_employment_contract() -> None:
    document = _document(
        "Трудовой договор",
        "1.1 Работодатель принимает Работника.",
        "2.1 Место работы и трудовая функция.",
        "3.1 Оплата труда.",
    )

    assert is_supported_employment_contract(document)


def test_rejects_unrelated_document() -> None:
    result = classify_document(_document("Счёт на оплату оборудования"))

    assert result.kind is DocumentKind.UNKNOWN
    assert result.document_type_id is None
    assert not is_supported_employment_contract(_document("Счёт на оплату оборудования"))


def test_empty_document_is_unknown() -> None:
    assert classify_document(_document()).kind is DocumentKind.UNKNOWN


def test_nda_is_recognized_without_typical_header() -> None:
    result = classify_document(NDA_WITH_UNUSUAL_HEADER)

    assert result.kind is DocumentKind.NDA
    assert result.document_type_id == "nda"
    labels = {item.label for item in result.evidence}
    assert {"предмет договора", "роли сторон"} <= labels
    assert "заголовок" not in labels


def test_employment_contract_with_nda_clause_stays_employment() -> None:
    result = classify_document(LABOR_WITH_NDA_SECTION)

    assert result.kind is DocumentKind.EMPLOYMENT
    assert result.matches("employment-contract")
    assert not result.matches("nda")


def test_mutual_nda_between_business_parties_is_nda() -> None:
    assert classify_document(MUTUAL_NDA_BETWEEN_CUSTOMER_AND_CONTRACTOR).kind is DocumentKind.NDA


def test_services_contract_with_confidentiality_clause_is_unsupported() -> None:
    result = classify_document(SERVICES_WITH_CONFIDENTIALITY_CLAUSE)

    assert result.kind is DocumentKind.UNSUPPORTED
    assert result.document_type_id is None


def test_combined_employment_and_nda_is_mixed() -> None:
    result = classify_document(EMPLOYMENT_AND_NDA_IN_ONE)

    assert result.kind is DocumentKind.MIXED
    assert result.document_type_id is None
    assert set(result.candidates) == {"employment-contract", "nda"}


def test_header_alone_does_not_decide() -> None:
    document = _document(
        "Соглашение о конфиденциальности",
        "1.1 Стороны договорились встретиться для обсуждения сотрудничества.",
    )

    assert classify_document(document).kind is DocumentKind.UNKNOWN


def test_result_is_serializable_with_evidence() -> None:
    data = classify_document(NDA_WITH_UNUSUAL_HEADER).to_dict()

    assert data["kind"] == "nda"
    assert data["document_type_id"] == "nda"
    assert data["evidence"] and all(item["quote"] for item in data["evidence"])
