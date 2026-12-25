"""Модуль правил: ценообразование по витринам, классификация, генерация контента.

Совмещает ТЗ-матрицу (05.11.2026) с рабочей версией бота.
Источник истины по допустимым полям карточки Flowwow: /categories/subCategoryProperties.
"""

import re
from typing import Dict, Any, List


ROOT_CATEGORIES = ["Букеты", "Свадебные", "Композиции", "Декор", "Доп. товары", "Растения"]

# Разделы каталога Tilda (множественный выбор, через ";")
TILDA_BOUQUET_CATEGORIES = {
    "Нежный": "nezhnij",
    "В стиле REN": "ren-style",
    "Розы": "roses",
    "Премиум": "premium",
    "Сезонные": "seasonal",
    "Свадебные": "wedding"
}
# Алиас из Мастер-ТЗ (обратная совместимость)
TILDA_CATEGORIES_LIST = list(TILDA_BOUQUET_CATEGORIES.keys())

YANDEX_OKPD2_MAP = {
    "роза": {"okpd2": "011921110", "tnved": "0603110000", "name": "Розы срезанные"},
    "гвоздика": {"okpd2": "011921120", "tnved": "0603120000", "name": "Гвоздики срезанные"},
    "орхидея": {"okpd2": "011921130", "tnved": "0603130000", "name": "Орхидеи срезанные"},
    "гладиолус": {"okpd2": "011921140", "tnved": "0603150000", "name": "Гладиолусы срезанные"},
    "хризантема": {"okpd2": "011921150", "tnved": "0603140000", "name": "Хризантемы срезанные"},
    "прочие": {"okpd2": "011921190", "tnved": "0603197000", "name": "Цветы срезанные прочие"}
}


# ------------------ Матрица ценообразования (Мастер-ТЗ) ------------------
def calculate_platform_prices(base_price: float, root_cat: str = "") -> Dict[str, int]:
    """
    От базовой цены (себестоимость/основа из МойСклада):
      Tilda +10% | Яндекс Карты = Tilda | Flowwow (base+150)*1.5 | Еда +30% | Маркет +50%
    Растения (решение владелицы 26.11): на Flowwow наценка 40% -> (base+150)*1.4.
    """
    base = float(base_price)
    price_tilda = int(round(base * 1.10))
    fw_mult = 1.40 if root_cat in ("Растения", "Зимние букеты") else 1.50
    return {
        "base": int(round(base)),
        "tilda": int(round(price_tilda / 10) * 10),
        "flowwow": int(round((base + 150.0) * fw_mult / 10) * 10),
        "yandex_eda": int(round(base * 1.30 / 10) * 10),
        "yandex_market": int(round(base * 1.50 / 10) * 10),
        "yandex_maps": int(round(price_tilda / 10) * 10)
    }


# ------------------ Классификация ------------------
def get_okpd2_code(name: str) -> Dict[str, str]:
    """ОКПД2 по названию (обёртка над картой ТЗ)."""
    n = (name or "").lower()
    for key, val in YANDEX_OKPD2_MAP.items():
        if key != "прочие" and key in n:
            return {"code": val["okpd2"], "name": val["name"], "tnved": val["tnved"]}
    d = YANDEX_OKPD2_MAP["прочие"]
    return {"code": d["okpd2"], "name": d["name"], "tnved": d["tnved"]}


def get_flowwow_subcategory(root_cat: str, is_mono: bool, sub_type: str = "") -> int:
    """
    subCategoryId Flowwow:
      1 Монобукеты | 2 Букеты (сборные/свадебные) | 3 Коробка | 4 Корзина | 5 Композиции | 7 Декор
    Полная версия (не упрощённая из ТЗ — сохранены корзины/коробки/декор).
    """
    if root_cat == "Букеты":
        return 1 if is_mono else 2
    elif root_cat == "Свадебные":
        return 2
    elif root_cat == "Композиции":
        st = (sub_type or "").lower()
        if "коробк" in st:
            return 3
        elif "корзин" in st:
            return 4
        return 5
    elif root_cat == "Декор":
        return 7
    elif root_cat == "Растения":
        return 14  # «Комнатные растения» (проверено: Драцена/Монстера активны с sub 14)
    elif root_cat == "Зимние букеты":
        return 454  # «Зимние букеты» в категории «Новый год» (list_categories 28.11)
    elif root_cat == "Новогодние композиции":
        return 452  # «Новогодние композиции» в категории «Новый год»
    elif root_cat == "Цветы поштучно":
        return 118  # «Цветы поштучно» в категории «Цветы» (list_categories 25.12)
    return 2


def calculate_margin(selling_price: float, cost_price: float) -> float:
    if selling_price <= 0:
        return 0.0
    return round(((selling_price - cost_price) / selling_price) * 100.0, 1)


# ------------------ Генераторы контента ------------------
def generate_flowwow_title(name: str, is_mono: bool, positions: List[Dict[str, Any]], variation_label: str = "") -> str:
    """SEO-название Flowwow: для авторских — + 2 ключевых цветка; для моно — количество + название."""
    if is_mono:
        total_qty = sum(int(p.get("qty", 1)) for p in positions) or ""
        return f"{total_qty} {name}".strip() if total_qty else name

    top = [p["name"] for p in positions
           if "лента" not in p["name"].lower() and "упаковка" not in p["name"].lower()][:2]
    flowers_str = " с " + " и ".join(f.lower() for f in top) if top else ""
    size_str = f" {variation_label}" if variation_label else ""
    return f"{name}{size_str}{flowers_str}".strip()


def care_tips(dpos: List[Dict[str, Any]]) -> str:
    """Точечный уход ТОЛЬКО под реальный состав букета (правило ТЗ)."""
    names = " ".join(str(p.get("name", "")).lower() for p in dpos or [])
    tips = []
    if "гортензия" in names:
        tips.append("гортензии нужен высокий уровень прохладной воды — до шапки стебля, "
                    "а лепестки можно слегка опрыскивать")
    if "тюльпан" in names:
        tips.append("тюльпаны любят ледяную воду и продолжают расти в вазе — учитывайте это при выборе высоты")
    if "роза" in names:
        tips.append("у роз удалите листья ниже уровня воды и поставьте в высокую вазу")
    if "хризантема" in names or "гвоздика" in names or "диантус" in names:
        tips.append("хризантемы и гвоздики отличаются стойкостью — им достаточно умеренного количества "
                    "воды комнатной температуры")
    if not tips:
        tips.append("подрежьте стебли под углом 45°, поставьте букет в прохладную воду и меняйте её каждые 1–2 дня")
    return "; ".join(tips[:2]).capitalize()


def generate_flowwow_description(name: str, dpos: List[Dict[str, Any]], style: str = "нежных",
                                 color_mood: str = "", packaging_label: str = "Пленка") -> str:
    """Описание Flowwow по ТЗ 07.11: 450-700 знаков, эмодзи, БЕЗ открыток (запрещено),
    уход точечно под состав, SEO-завершение про доставку в аквабоксе."""
    flowers_list = ", ".join(f"{p['name']} — {int(p['qty'])} шт" for p in dpos) or name
    return (
        f"Авторский букет «{name}» от цветочной студии REN, Санкт-Петербург 🌿\n\n"
        f"Состав: {flowers_list}. Игра {style} оттенков, воздушная фактура и фирменная "
        f"сборка REN — композиция выглядит так, будто её только собрали в саду 🌸\n\n"
        f"Кому дарить: любимой девушке 💕, маме 🤱, подруге, коллеге. Повод: день рождения 🎂, "
        f"юбилей, свидание, годовщина — или просто без повода, чтобы сделать день теплее ✨\n\n"
        f"Уход за букетом: {care_tips(dpos)}. В комплекте — кризал для продления стойкости цветов.\n\n"
        f"Доставляется по Санкт-Петербургу в фирменной упаковке — "
        f"цветы приезжают такими же свежими, какими покинули студию 💐"
    )


def generate_tilda_seo_and_text(name: str, positions: List[Dict[str, Any]], style: str = "авторский",
                                noun: str = "Букет", is_nc: bool = False) -> Dict[str, str]:
    """SEO-комплект Tilda: Title/Description/Keywords, 6 alt-текстов, продающий текст.
    Для длинных старых названий (>25 симв) — шаблон от существительного и состава."""
    flowers_sample = ", ".join(p["name"] for p in positions[:2]) if positions else "цветами"
    if noun == "Цветы поштучно":
        # Штучные цветы (25.12): своё SEO — без «букета»
        flower = (positions[0]["name"] if positions else str(name)).lower()
        return {
            "title": _cut_tw(f"Цветы поштучно «{name}» — купить в СПб | REN", 70),
            "description": (f"Свежие цветы поштучно «{name}» от студии REN в Санкт-Петербурге. "
                            f"Отборный стебель утренней поставки, бережная сборка флористом. "
                            f"Доставка по СПб.")[:170],
            "keywords": (f"купить цветы поштучно спб, {flower} поштучно санкт-петербург, "
                         f"свежие срезанные цветы, доставка цветов спб"),
            "text": (f"Свежий {flower} — цветы поштучно от студии REN. Каждый стебель отбираем "
                     f"вручную: свежесть среза, упругость бутона, длина цветоноса. Соберём нужное "
                     f"количество и оформим бережно, с влагой у среза.\n\n"
                     f"Цветы доставляются в защитной транспортировочной упаковке."),
            "alt_1": f"Свежий {flower} крупным планом — цветы поштучно REN",
            "alt_2": f"{flower} в руках флориста, студия REN",
            "alt_3": f"Бутон {flower} крупным планом, цветы поштучно",
            "alt_4": f"{flower} — отборный стебель утренней поставки",
            "alt_5": f"Цветы поштучно {flower} от студии REN",
            "alt_6": "Доставка цветов поштучно по Санкт-Петербургу — REN",
        }
    if len(str(name)) > 25 and positions:
        _ins = _instrumental  # локальная ссылка на модульную функцию
        flowers_ins = ", ".join(_ins(p["name"]) for p in positions[:2])
        lead = f"{noun.lower()} с {flowers_ins.lower()}"
        title = _cut_tw(f"{noun} с {flowers_ins} — купить с доставкой в СПб | REN", 70)
        desc = (f"{noun} с {flowers_ins} от студии REN в Санкт-Петербурге. Свежие цветы "
                f"утренней поставки, сборка флористом в день доставки. Быстрая доставка по СПб.")
        keywords = (f"купить {noun.lower()} спб, {flowers_sample.lower()}, доставка цветов "
                    f"санкт-петербург, {noun.lower()} с доставкой, студия ren")
        short = str(name)[:30]
    elif noun.lower() == "композиция":
        # Отдельное SEO композиций Tilda (19.12): не «букет», для НК — «новогодняя композиция»
        head_noun = "Новогодняя композиция" if is_nc else "Авторская композиция"
        _ins = ", ".join(_instrumental(p["name"]) for p in positions[:2]) if positions else flowers_sample.lower()
        lead = f"{head_noun.lower()} {name} с {_ins}"
        title = _cut_tw(f"{head_noun} «{name}» с {_ins} в СПб — купить с доставкой | REN", 70)
        desc = (f"{head_noun} «{name}» с {_ins} от студии REN в Санкт-Петербурге. "
                f"Свежие премиум-сорта, сборка флористом в день доставки. Быстрая доставка по СПб.")
        if is_nc:
            keywords = (f"новогодняя композиция спб, купить новогоднюю композицию, "
                        f"композиция на новый год, {name.lower()}, новогодний декор спб")
        else:
            keywords = (f"композиция {name.lower()} спб, купить цветочную композицию спб, "
                        f"авторская композиция ren, доставка цветов санкт-петербург")
        short = f"{name}"
    else:
        lead = f"букет {name} с {flowers_sample.lower()}"
        _ins = ", ".join(_instrumental(p["name"]) for p in positions[:2]) if positions else flowers_sample.lower()
        title = _cut_tw(f"Букет «{name}» с {_ins} в СПб — купить с доставкой | REN", 70)
        desc = (f"Закажите букет «{name}» с {_ins} в Санкт-Петербурге от мастерской REN. "
                f"Свежие премиум-сорта, сборка флористом в день доставки. Быстрая доставка по СПб.")
        keywords = (f"купить букет {name.lower()} спб, доставка цветов санкт-петербург, "
                    f"авторский букет ren, цветы на день рождения спб")
        short = f"{name}"
    # антидубль: имя не должно начинаться со слова-категории
    short = re.sub(rf"^\s*{re.escape(noun.lower())}\s+", "", short.lower(), flags=re.I).strip() or short
    prod_text = (
        f"{noun} «{short}» собран в узнаваемом почерке студии REN: сложная колористика, "
        f"воздух между бутонами и игра фактур. Состав: {flowers_sample}.\n\n"
        f"Букет доставляется в фирменной упаковке, в комплекте кризал для продления жизни цветов."
    )
    return {
        "title": title,
        "description": desc[:170],
        "keywords": keywords,
        "text": prod_text,
        "alt_1": f"{noun} {short} общий вид с доставкой в СПб",
        "alt_2": f"{noun} {short} в руках флориста студия REN",
        "alt_3": f"Состав и бутоны: {flowers_sample} крупным планом",
        "alt_4": f"Фактурная сборка {lead} в стиле REN вид сверху",
        "alt_5": f"Фирменное оформление {lead} студия REN",
        "alt_6": f"{noun} {short} — доставка цветов по Санкт-Петербургу"
    }


def generate_yandex_eda_row(base_art: str, name: str, size: str, base_price: float,
                            positions: List[Dict[str, Any]], cover_url: str) -> Dict[str, Any]:
    """Строка данных Яндекс Еды (авторские букеты) по регламенту ТЗ.
    ВНИМАНИЕ: CSV-импорт ЛК НЕ принимает юр. поля — okpd2/compliance/state_reg
    проставляются в редакторе карточки отдельным шагом."""
    prices = calculate_platform_prices(base_price)
    top_flower = (positions[0]["name"] if positions else "цветами").lower()
    weights = {"S": 0.6, "M": 0.9, "L": 1.4}
    eda_desc = (
        f"Авторский букет «{name}» в фирменном стиле студии REN. "
        f"В составе: {', '.join(p['name'] for p in positions)}. "
        f"Идеальный подарок на день рождения или свидание. "
        f"Свежие цветы утренней поставки, кризал в комплекте, доставка по Санкт-Петербургу."
    )
    return {
        "id": f"{base_art}-{size}",
        "name": f"Авторский букет «{name}» {size} • с {top_flower}"[:45],
        "category": "Авторские букеты",
        "price": prices["yandex_eda"],
        "description": eda_desc,
        "weight": weights.get(size.upper(), 1.0),
        "unit": "шт",
        "in_pack": 1,
        "manufacturer": "REN",
        "country": "Россия",
        "okpd2": "011921190",
        "tnved": "0603197000",
        "picture": cover_url,
        "compliance": "Не требуется",
        "state_reg": "Не требуется"
    }


# ------------------ Яндекс Маркет: SEO и подсчёты ------------------
MARKET_COLOR_IDS = {
    "белый": 17946836, "кремовый": 14898800, "розовый": 17367592,
    "красный": 14898056, "сиреневый": 14896158, "жёлтый": 15271148,
    "зеленый": None, "зелёный": None, "темный": None, "разноцветный": None
}

EXCLUDE_FROM_STEMS = (
    "упаковка", "пленк", "плёнк", "лента", "кризал", "открытка",
    "аквабокс", "коробка", "корейк", "тишью", "фоамиран", "подкормка", "бант",
    "оазис"  # основа под сухоцветы, а не цветок — не в название и не в состав (14.12)
)


def market_color_value_id(color_label: str):
    """Маппинг цвета из меню бота на id значения Маркета (14871214)."""
    c = (color_label or "").lower()
    for name, vid in MARKET_COLOR_IDS.items():
        if name in c:
            return vid
    return None


def count_stems(positions: List[Dict[str, Any]]) -> int:
    """Реальное число цветов: без упаковки, лент, открыток, аквабокса, кризала."""
    total = 0
    for p in positions or []:
        name = str(p.get("name", "")).lower()
        if any(exc in name for exc in EXCLUDE_FROM_STEMS):
            continue
        try:
            total += int(p.get("qty", 1))
        except (TypeError, ValueError):
            total += 1
    return total or 1


def generate_market_seo_description(name: str, composition_str: str,
                                    height_cm: int, width_cm: int, packaging: str) -> str:
    """SEO-описание Маркета: 700+ знаков, LSI-ключи. Без запрещённых слов:
    «подарок», «бесплатно», «скидка», «хит», «новинка» — иначе карточку режут."""
    return (
        f"Авторский букет «{name}» от цветочной студии REN в Санкт-Петербурге.\n\n"
        f"Состав букета: {composition_str}. Высота — {height_cm} см, диаметр — {width_cm} см. "
        f"Оформление: {packaging.lower()}.\n\n"
        f"Букет подойдёт на день рождения, юбилей, свидание, годовщину или как знак внимания "
        f"без повода — для любимой девушки, мамы, подруги или коллеги. Свежие цветы сортируются "
        f"флористами в день сборки, поэтому букет долго держит форму и насыщенность оттенков.\n\n"
        f"В комплекте кризал для продления стойкости цветов. Доставка по Санкт-Петербургу "
        f"в фирменной упаковке.\n\n"
        f"Студия REN: авторская сборка профессиональными флористами, строгий отбор свежих "
        f"цветов на поставке, бережная доставка по Санкт-Петербургу в защитном боксе.\n\n"
        f"Уход за букетом: {care_tips([{'name': n} for n in composition_str.split(',')])}."
    )


FILTER_COLOR_IDS = {
    "белый": 13887686, "кремовый": 13887677, "розовый": 13891903,
    "красный": 13891866, "сиреневый": 13898990, "жёлтый": 13891805,
    "зеленый": 13891809, "зелёный": 13891809, "темный": 13899071,
    "разноцветный": 15727440
}


def market_filter_color_id(color_label: str):
    c = (color_label or "").lower()
    for name, vid in FILTER_COLOR_IDS.items():
        if name in c:
            return vid
    return None


# ------------------ SEO-названия для маркетплейсов (ТЗ 07.11.2026) ------------------
COLOR_ADJECTIVES = {
    "Белый": "светлый", "Кремовый": "нежный кремовый", "Нежный": "нежный",
    "Розовый": "нежный", "Красный": "страстный алый", "Темный": "стильный винный",
    "Сиреневый": "лавандовый", "Жёлтый": "солнечный", "Зеленый": "свежий",
    "Разноцветный": "авторский", "Осенние": "осенний", "Зимние": "зимний",
    "Весенние": "весенний", "День Матери": "нежный", "Стиль REN": "авторский",
    "Премиум": "премиальный", "Монобукеты": "элегантный", "Розы": "нежный",
}

GREEN_WORDS = ("эвкалипт", "писташ", "раскус", "аспарагус", "буплерум", "зелень",
               "салал", "рускус", "питтоспорум", "хамелациум")


INFLECT = {  # имя цветка -> творительный падеж (для «с ...»)
    "роза": "розой", "хризантема": "хризантемой", "гортензия": "гортензией",
    "эустома": "эустомой", "гвоздика": "гвоздикой", "тюльпан": "тюльпаном",
    "пион": "пионом", "гербера": "герберой", "альстромерия": "альстромерией",
    "гипсофила": "гипсофилой", "маттиола": "маттиолой", "диантус": "диантусом",
    "ранункулюс": "ранункулюсом", "анемона": "анемоной", "лилия": "лилией",
    "ирис": "ирисом", "фрезия": "фрезией", "георгин": "георгином",
    "протея": "протеей", "калла": "каллой", "фиалка": "фиалкой",
    "дельфиниум": "дельфиниумом", "клематис": "клематисом", "твидия": "твидией",
    "эвкалипт": "эвкалиптом", "подсолнух": "подсолнухом", "амариллис": "амариллисом",
    "астра": "астрой", "сирень": "сиренью", "мимоза": "мимозой",
    "орхидея": "орхидеей", "нарцисс": "нарциссом", "гладиолус": "гладиолусом",
    "лаванда": "лавандой", "статица": "статицей", "антуриум": "антуриумом",
    "бруния": "брунией", "гиперикум": "гиперикумом", "писташ": "писташем",
    "амарант": "амарантом", "листья": "листьями",
    "нерине": "нерине", "сантини": "сантини",  # несклоняемые
    "молюцелла": "молюцеллой", "брасика": "брасикой", "хамелациум": "хамелациумом",
}

# родовые названия, которые НЕ сортовые имена — остаются со строчной буквы
NON_SORT_WORDS = {"дуб", "дуба", "дубом", "бергграсс", "берграсс", "папоротник"}


INFLECT_ADJ = {  # цвет-прилагательное -> творительный падеж
    "белая": "белой", "белый": "белым", "розовая": "розовой", "розовый": "розовым",
    "красная": "красной", "красный": "красным", "желтая": "желтой", "жёлтая": "жёлтой",
    "сиреневая": "сиреневой", "кремовая": "кремовой", "оранжевая": "оранжевой",
    "фиолетовая": "фиолетовой", "голубая": "голубой", "винная": "винной",
    "синяя": "синей", "зеленая": "зеленой", "зелёная": "зелёной", "бордовая": "бордовой",
    "новогодняя": "новогодней", "новогодний": "новогодним", "новогоднее": "новогодним",
    "светлая": "светлой", "светлый": "светлым", "тёмная": "тёмной", "темная": "темной",
    "коралловая": "коралловой", "жёлтая": "жёлтой", "сиреневый": "сиреневым",
    "голубой": "голубым", "синий": "синим", "зеленый": "зеленым", "белый": "белым",
}


def _instrumental(flower_name: str) -> str:
    """'Хризантема Бигуди' -> 'хризантемой Бигуди'; 'Гортензия голубая' -> 'гортензией голубой'."""
    words = flower_name.split()
    low = [w.lower() for w in words]
    for i in range(len(words) - 1, -1, -1):
        if low[i] in INFLECT:
            words[i] = INFLECT[low[i]]
            for j in range(i + 1, len(words)):
                if low[j] in INFLECT_ADJ:
                    words[j] = INFLECT_ADJ[low[j]]
                elif low[j] in ("кустовая", "кустовой"):
                    words[j] = "кустовой"
                elif low[j] in ("пионовидная", "пионовидной"):
                    words[j] = "пионовидной"
                elif low[j] in ("одноголовая", "одноголовой"):
                    words[j] = "одноголовой"
                else:
                    words[j] = words[j].title()  # сортовое имя: 'Франц Мондиаль'
            break
    else:
        # цветок неизвестен: склоняем ПЕРВОЕ слово (название), а не последнее
        w0 = words[0].lower()
        if w0.endswith("я"):
            words[0] = w0[:-1] + "ей"
        elif w0.endswith("а"):
            words[0] = w0[:-1] + "ой"
        else:
            words[0] = w0 + "ом"
    # склонённое слово и всё до него — строчными, сортовые именя после — с большой
    return " ".join(words).lower() if words[0].islower() and len(words) == 1 else _fix_case(words)


def _fix_case(words: list) -> str:
    """Первое слово строчное (склонённое), сортовые имена — с большой буквы."""
    out = [words[0].lower()]
    for w in words[1:]:
        lw = w.lower()
        if lw in INFLECT_ADJ.values():
            out.append(lw)  # уже просклоняно — не трогаем
        elif lw in INFLECT_ADJ:
            out.append(INFLECT_ADJ[lw])
        elif lw in ("кустовая", "кустовой", "пионовидная", "пионовидной"):
            out.append(lw)
        elif lw in NON_SORT_WORDS:
            out.append(lw)
        else:
            out.append(w.title())
    return " ".join(out)


def _cut_at_word(text: str, limit: int) -> str:
    """Обрезка до лимита по границе слова (не на полуслове)."""
    if len(text) <= limit:
        return text
    return text[:limit].rsplit(" ", 1)[0].rstrip(" ,—(")


_cut_tw = _cut_at_word


def build_marketplace_title(bouquet_name: str, color_or_season: str,
                            dpos: List[Dict[str, Any]], limit: int = 100,
                            noun: str = "Букет", quoted: bool = True,
                            seo_suffix: str = "", market_style: bool = False,
                            size_label: str = "", prefix_adj: str = "") -> str:
    """Формула названия.
    Маркет (market_style=True) — ОФИЦИАЛЬНАЯ схема Маркета: тип + производитель + «товар»
    + характеристики (состав). БЕЗ «купить», доставки, рекламных призывов (запрещены),
    БЕЗ эмодзи. Размер — как признак варианта (уникальность названий).
    Flowwow/Еда — формула ТЗ с прилагательным и гео-хвостом."""
    name = str(bouquet_name).strip()
    name_low = name.lower()
    if market_style:
        base = f"{noun} REN «{name}»"
        if size_label:
            base += f" размер {size_label}"
    elif prefix_adj:
        base = f"{prefix_adj} {noun.lower()} «{name}»"
    else:
        adj = COLOR_ADJECTIVES.get(color_or_season, "авторский")
        color_key = re.sub(r"[^А-Яа-яЁёA-Za-z-]", "", str(color_or_season))
        adj = COLOR_ADJECTIVES.get(color_key, adj)
        if quoted:
            base = f"{noun} {adj} «{name}»"
        else:
            base = f"{noun} {name}"  # старые названия — без прилагательного
    limit_body = limit - len(seo_suffix) - 1 if seo_suffix else limit
    # если в названии уже есть цветы — не дублируем перечень.
    # ВАЖНО: 'розовый/розовая' в названии НЕ считается розой (?!\w*ов исключает).
    flower_stems = ("роз", "тюльп", "пион", "гвозд", "хриз", "гортенз", "эустом",
                    "диант", "гербер", "альстр", "маттиол", "гипсоф", "ирис", "калла",
                    "фрез", "лили", "орхид", "георгин", "проте", "анемон", "ранункул",
                    "астр", "нарцисс", "гладиол", "сирен", "мимоз", "лаванд", "амарилл",
                    "твид", "клемат", "дельфин")
    has_flowers = any(re.search(rf"\b{re.escape(st)}(?!ов)", name_low) for st in flower_stems)
    if has_flowers:
        body = _cut_at_word(base, limit_body)
    else:
        flowers: List[str] = []
        for p in dpos or []:
            n = str(p.get("name", "")).lower()
            if not n or any(g in n for g in GREEN_WORDS) or "игрушк" in n:
                continue  # декор (игрушки) не перечисляем в названии как цветок
            if n not in flowers:
                flowers.append(n)
        body = base
        if flowers:
            added = []
            for fl in flowers[:8]:
                cand = f"{body}{', ' if added else ' с '}{_instrumental(fl)}"
                if len(cand) <= limit_body:
                    body = cand
                    added.append(fl)
                else:
                    break
            if not added:
                body = _cut_at_word(f"{base} с {_instrumental(flowers[0])}", limit_body)
    title = f"{body} {seo_suffix}".strip() if seo_suffix else body
    result = _cut_at_word(title.strip().rstrip(","), limit)
    # Маркет: строго 75-256. Если коротко — добавляем допустимые характеристики
    if market_style and len(result) < 75:
        result = _cut_at_word(result + " — авторская сборка, свежие цветы утренней поставки, "
                              "премиум-сорта", limit)
    return result


# ------------------ Очистка названий из МойСклада ------------------
# Идеальное решение — чистые названия в самом МойСкладе; это страховка на лету.
# Работает по токенам: сокращение -> нормальное слово; технические токены выбрасываются.
TOKEN_MAP = {
    "хрз": "хризантема", "гвзд": "гвоздика", "горт": "гортензия",
    "гортензи": "гортензия",  # частая опечатка в МойСкладе
    "альстр": "альстромерия", "герб": "гербера", "тюльп": "тюльпан",
    "эуст": "эустома", "эвк": "эвкалипт", "рз": "роза", "роз": "роза",
    "пионвидн": "пионовидная", "пионовидн": "пионовидная",
    "маттиол": "маттиола", "матиол": "маттиола", "ранункул": "ранункулюс",
    "гипсоф": "гипсофила", "дельфин": "дельфиниум", "гладиол": "гладиолус",
    "диант": "диантус", "гвозд": "гвоздика", "эустома": "эустома (лизиантус)",
    "твид": "твидия", "клемат": "клематис",
    "франц": "французская",  # сокращение МойСклада: 'Роза Франц Нина'
}
# Известные цветы для fuzzy-нормализации опечаток («гортензи» -> «гортензия»)
KNOWN_FLOWERS = ("хризантема", "гортензия", "роза", "гвоздика", "тюльпан", "пион",
                 "альстромерия", "гербера", "гипсофила", "маттиола", "эустома",
                 "диантус", "дельфиниум", "клематис", "твидия", "эвкалипт",
                 "анемона", "ранункулюс", "лилия", "ирис", "фрезия", "протея",
                 "орхидея", "георгин", "астра", "сирень", "мимоза", "амариллис",
                 "нарцисс", "гладиолус", "калла", "статица", "лаванда")
DROP_TOKENS = {"однг", "одноголов", "одноголовая", "имп", "импорт", "экв", "гол",
               "60см", "50см", "70см", "40см",
               # размерные/технические хвосты МойСклада — покупателю не нужны
               # (владелица 08.12: «Нобилис М» → «Нобилис»)
               "м", "l", "s", "xl", "xxl", "см",
               "мал", "маленький", "маленькая", "средний", "средняя", "средн",
               "большой", "большая"}
COLOR_WORDS = {"белая", "белый", "розовая", "розовый", "красная", "красный",
               "желтая", "жёлтая", "желтый", "сиреневая", "сиреневый", "кремовая",
               "кремовый", "оранжевая", "оранжевый", "фиолетовая", "голубая"}

# Позиции, которые НЕ показываем покупателю (упаковка, расходники)
DISPLAY_EXCLUDES = EXCLUDE_FROM_STEMS


def clean_position_name(raw: str) -> str:
    """'хрз однг БИГУДИ' -> 'Хризантема Бигуди'; 'роза куст' -> 'Роза кустовая'.
    Опечатки цветов исправляются fuzzy-по совпадению с начала ('гортензи' -> 'Гортензия')."""
    tokens = []
    for tok in str(raw or "").lower().replace(",", " ").split():
        if tok in DROP_TOKENS:
            continue
        if re.fullmatch(r"\d{1,3}(?:см)?", tok):
            continue  # ростовка/размер из МойСклада ('Илекс 70', 'Туя 40см') — не в название (19.12)
        tok = TOKEN_MAP.get(tok, tok)
        if tok in KNOWN_FLOWERS or tok in TOKEN_MAP.values():
            tokens.append(tok)
            continue
        # fuzzy: 'гортензи' -> 'гортензия', 'хризантем' -> 'хризантема'
        if len(tok) >= 5:
            hit = next((kf for kf in KNOWN_FLOWERS if kf.startswith(tok)), None)
            if hit:
                tok = hit
        tokens.append(tok)
    pretty = []
    for i, tok in enumerate(tokens):
        if tok in ("куст", "кустовая") and i > 0 and tokens[i - 1] in ("хризантема", "роза", "гвоздика"):
            pretty.append("кустовая")
            continue
        if tok in ("пионовид", "пионовидная") and i > 0 and tokens[i - 1] == "роза":
            pretty.append("пионовидная")
            continue
        if tok == "французская" and i > 0 and tokens[i - 1] == "роза":
            pretty.append("французская")
            continue
        if tok in ("куст", "пионовид") and i == 0:
            continue  # висячий модификатор без цветка
        word = tok.title()
        if i > 0 and tok in COLOR_WORDS:
            word = tok.lower()  # цвет после названия: 'Гортензия белая'
        pretty.append(word)
    return " ".join(pretty) if pretty else str(raw or "").strip()


def display_positions(positions: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """Состав для показа покупателю: без упаковки/лент/открыток, с чистыми названиями."""
    out = []
    for p in positions or []:
        raw = str(p.get("name", ""))
        low = raw.lower()
        if any(exc in low for exc in DISPLAY_EXCLUDES):
            continue
        try:
            qty = int(p.get("qty", 1))
        except (TypeError, ValueError):
            qty = 1
        out.append({"name": clean_position_name(raw), "qty": qty})
    return out


# ------------------ Растения (комнатные, в горшках) ------------------
# ТН ВЭД ЕАЭС: 0602 90 910 0 — цветущие с бутонами/цветками; 0602 90 950 0 — прочие живые растения
PLANT_TNVED_FLOWERING = "0602909100"
PLANT_TNVED_DEFAULT = "0602909500"
PLANT_OKPD2 = {"code": "01.19.23", "name": "Цветы горшечные (комнатные растения)"}

# Слова-маркеры цветущих видов (для ТН ВЭД и параметра «Вид» на Маркете)
FLOWERING_PLANT_WORDS = ("орхидея", "фаленопсис", "антуриум", "спатифиллум", "стефанотис",
                         "жасмин", "гардени", "гибискус", "цикламен", "азалия", "герань",
                         "пеларгония", "бегония", "цинерария", "каланхоэ", "сенполия", "фиалка")


def is_flowering_plant(name: str) -> bool:
    low = (name or "").lower()
    return any(w in low for w in FLOWERING_PLANT_WORDS)


def plant_tnved(name: str) -> str:
    return PLANT_TNVED_FLOWERING if is_flowering_plant(name) else PLANT_TNVED_DEFAULT


def build_plant_title(name: str, height_cm: int = 0, pot_cm: int = 0, limit: int = 100,
                      with_brand: bool = True) -> str:
    """Название карточки растения: вид + сорт + габариты. Без слова «букет».
    with_brand=False — для Flowwow (владелица 26.11: «REN» в названии на Флау не нужен)."""
    dims = ""
    if pot_cm and height_cm:
        dims = f", высота {height_cm} см, диаметр горшка {pot_cm} см"
    elif height_cm:
        dims = f", высота {height_cm} см"
    brand = " — REN" if with_brand else ""
    title = f"Комнатное растение {name} в горшке{dims}{brand}"
    return title[:limit]


def generate_plant_description(name: str, height_cm: int = 0, pot_cm: int = 0,
                               platform: str = "") -> str:
    """Описание растения: уход, свет/полив, доставка. БЕЗ аквабокса/открыток/«бесплатно»."""
    dims = []
    if height_cm:
        dims.append(f"высота ~{height_cm} см")
    if pot_cm:
        dims.append(f"диаметр горшка {pot_cm} см")
    dims_txt = f" ({', '.join(dims)})" if dims else ""
    base = (
        f"Комнатное растение {name}{dims_txt} от цветочной студии REN, Санкт-Петербург.\n\n"
        f"Живое растение в транспортировочном горшке — здоровое, адаптированное к квартире, "
        f"с аккуратной кроной. Подойдёт для дома и офиса, станет спокойным зелёным акцентом "
        f"в интерьере и хорошим подарком, который живёт годами.\n\n"
        f"Уход: яркий рассеянный свет без прямого полуденного солнца; полив умеренный, "
        f"после подсыхания верхнего слоя грунта; комнатная температура 18–25 °C, "
        f"берегите от сквозняков. При необходимости подскажем по пересадке и уходу.\n\n"
    )
    if platform == "market":
        # Маркет: без эмодзи и региона в конце — просто про товар
        return base + "Растение бережно упаковывается для перевозки."
    return base + (
        "Доставляем по Санкт-Петербургу в день заказа — растение приезжает в защитной "
        "упаковке, грунт закреплён, листья не помнутся."
    )
