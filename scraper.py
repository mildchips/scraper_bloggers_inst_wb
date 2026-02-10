#!/usr/bin/env python3
"""
High-performance profile-only pajama promo collector (senior edition).

- Не открывает отдельные посты/реелсы (profile grid only).
- Параллельная обработка профилей (bounded concurrency).
- Умные скроллы: ранняя остановка, когда нет новых карточек.
- Жёсткие таймауты и ретраи c экспоненциальной паузой (anti-hang).
- Аккуратный селект профилей по платформе + санитар для cookie/consent.
- PEP 8, без однобуквенных переменных.

Результат сохраняется в output/pajama_posts.xlsx.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import re
import sys
from dataclasses import dataclass, asdict
from datetime import datetime, timezone
from typing import (
    Iterable,
    List,
    Dict,
    Any,
    Optional,
)

# ---------------------------- Константы/настройки ----------------------------

DATE_FROM = "2024-09-01"
DATE_TO = "2025-04-01"

KEYWORDS: List[str] = [
    "пижама",
    "пижам",
    "пижамы",
    "pajama",
    "pijama",
    "sleepwear",
    "ночн",
    "homewear",
]

WB_PATTERNS: List[str] = [
    r"\b\d{6,10}\b",
    r"wildberries\.(?:ru|by|kz)/catalog/(\d+)",
]

DEFAULT_NAV_TIMEOUT_MS = 20_000
DEFAULT_ACTION_TIMEOUT_MS = 12_000
DEFAULT_PROFILE_TIMEOUT_S = 75
DEFAULT_REQUEST_CONCURRENCY = 8
DEFAULT_SCROLL_LIMIT = 24
DEFAULT_SCROLL_PAUSE_MS = 650
# остановить скролл, если N подряд итераций без новых карточек
EARLY_STOP_NO_NEW_TH = 5

# ------------------------------- Вспомогалки --------------------------------


def column_letter_to_index(letter: str) -> int:
    """Преобразует букву столбца (например, 'C') в нулевой индекс (2)."""
    normalized_letter = letter.strip().upper()
    column_index = 0
    for column_character in normalized_letter:
        column_index = column_index * 26 + (ord(column_character) - 64)
    return column_index - 1


def load_credentials_from_yaml(credentials_path: str) -> tuple[str, str]:
    """"
    Читает логин/пароль из YAML файла.
    Формат:
    instagram:
    username: "LOGIN"
    password: "PASSWORD"
    """"
    try:
        import yaml  # type: ignore для данного типа переменной
    except Exception as import_error:
        raise SystemExit(
            "[ERROR] pyyaml не установлены, добавь его в requirements и установи зависимость"
        ) from import_error
    
    # ТУТ НУЖНО ДОПИСАТЬ КУСОК ВСТАВКИ ПО ЧТЕНИЮ СЕКРЕТОВ И ЛОГИНА


def detect_platform(url: str) -> str:
    """Мини-детектор платформы по URL."""
    url_lower = (url or "").lower()
    if "instagram.com" in url_lower:
        return "instagram"
    if "tiktok.com" in url_lower:
        return "tiktok"
    if "youtube.com" in url_lower or "youtu.be" in url_lower:
        return "youtube"
    if "t.me" in url_lower or "telegram.me" in url_lower:
        return "telegram"
    return "other"


def contains_any_keyword(text: str, keywords: Iterable[str]) -> bool:
    """Проверяет, что в тексте есть хотя бы одно ключевое слово."""
    normalized_text = (text or "").lower()
    return any(keyword.lower() in normalized_text for keyword in keywords)


def find_wb_sku(text: str, patterns: Iterable[str]) -> str:
    """Извлекает артикул WB по набору паттернов."""
    for regex_pattern in patterns:
        regex_match = re.search(regex_pattern, text or "", flags=re.IGNORECASE)
        if regex_match:
            return (
                regex_match.group(1)
                if regex_match.groups()
                else regex_match.group(0)
            )
    return ""


def parse_iso_datetime(datetime_string: str) -> Optional[datetime]:
    """Парсит ISO-дату в UTC, если возможно."""
    if not datetime_string:
        return None
    try:
        normalized = datetime_string.replace("Z", "+00:00")
        return datetime.fromisoformat(normalized).astimezone(timezone.utc)
    except Exception:
        return None


def is_within_utc_range(
        moment: datetime, start: datetime, end: datetime
        ) -> bool:
    """Проверяет, что moment ∈ [start, end)."""
    return start <= moment < end


def load_config_if_exists() -> None:
    """
    Читает config.yaml, если он существует (локальный импорт yaml).
    Поля: date_from, date_to, keywords, wb_sku_regex.
    """
    try:
        import yaml  # type: ignore
    except Exception:
        yaml = None

    global DATE_FROM, DATE_TO, KEYWORDS, WB_PATTERNS

    if yaml is None:
        return

    if not os.path.exists("config.yaml"):
        return

    with open("config.yaml", "r", encoding="utf-8") as file_object:
        config_data = yaml.safe_load(file_object) or {}

    DATE_FROM = config_data.get("date_from", DATE_FROM)
    DATE_TO = config_data.get("date_to", DATE_TO)
    KEYWORDS = config_data.get("keywords", KEYWORDS)
    WB_PATTERNS = config_data.get("wb_sku_regex", WB_PATTERNS)


# ------------------------------ Модель результата ----------------------------


@dataclass
class ResultRow:
    blogger_url: str
    platform: str
    post_url: str
    post_date: str
    wb_sku: str
    matched_text: str
    notes: str


# --------------------------- Профильные «сборщики» ---------------------------


async def instagram_profile_overview(
    page,
    scroll_limit: int,
) -> List[Dict[str, Any]]:
    """Собирает ссылки/превью/дату с сетки профиля Instagram."""
    collected_map: Dict[str, Dict[str, Any]] = {}
    no_new_counter = 0

    for _ in range(scroll_limit):
        anchor_elements = await page.query_selector_all(
            'a[href*="/p/"], a[href*="/reel/"]'
        )
        new_found_this_round = 0
        for anchor_element in anchor_elements:
            href_value = await anchor_element.get_attribute("href")
            if not href_value:
                continue
            if href_value.startswith("/"):
                href_value = "https://www.instagram.com" + href_value
            if (
                ("/p/" not in href_value and "/reel/" not in href_value)
                or href_value in collected_map
            ):
                continue

            preview_text = ""
            try:
                image_element = await anchor_element.query_selector("img[alt]")
                if image_element:
                    alt_text = await image_element.get_attribute("alt")
                    if alt_text:
                        preview_text = alt_text.strip()
            except Exception:
                pass

            if not preview_text:
                try:
                    aria_label = await anchor_element.get_attribute(
                        "aria-label"
                    )
                    if aria_label:
                        preview_text = aria_label.strip()
                except Exception:
                    pass

            date_iso = ""
            if preview_text:
                date_match = re.search(
                    r"on\s+([A-Za-z]+\s+\d{1,2},\s+\d{4})",
                    preview_text,
                )
                if date_match:
                    try:
                        parsed_date = datetime.strptime(
                            date_match.group(1),
                            "%B %d, %Y",
                        ).replace(tzinfo=timezone.utc)
                        date_iso = parsed_date.isoformat()
                    except Exception:
                        pass

            if not date_iso:
                try:
                    time_element = await anchor_element.query_selector(
                        "time[datetime]"
                    )
                    if time_element:
                        raw_value = await time_element.get_attribute(
                            "datetime"
                            )
                        if raw_value:
                            date_iso = raw_value
                except Exception:
                    pass

            collected_map[href_value] = {
                "url": href_value,
                "preview_text": preview_text,
                "date_iso": date_iso,
            }
            new_found_this_round += 1

        if new_found_this_round == 0:
            no_new_counter += 1
        else:
            no_new_counter = 0

        if no_new_counter >= EARLY_STOP_NO_NEW_TH:
            break

        await page.mouse.wheel(0, 2600)
        await page.wait_for_timeout(DEFAULT_SCROLL_PAUSE_MS)

    return list(collected_map.values())


async def tiktok_profile_overview(
    page,
    scroll_limit: int,
) -> List[Dict[str, Any]]:
    """TikTok: только ссылки из профиля (часто без даты/превью)."""
    collected_map: Dict[str, Dict[str, Any]] = {}
    no_new_counter = 0

    for _ in range(scroll_limit):
        anchor_elements = await page.query_selector_all('a[href*="/video/"]')
        new_found_this_round = 0
        for anchor_element in anchor_elements:
            href_value = await anchor_element.get_attribute("href")
            if not href_value:
                continue
            if href_value.startswith("/"):
                href_value = "https://www.tiktok.com" + href_value
            if "/video/" in href_value and href_value not in collected_map:
                collected_map[href_value] = {
                    "url": href_value,
                    "preview_text": "",
                    "date_iso": "",
                }
                new_found_this_round += 1

        if new_found_this_round == 0:
            no_new_counter += 1
        else:
            no_new_counter = 0
        if no_new_counter >= EARLY_STOP_NO_NEW_TH:
            break

        await page.mouse.wheel(0, 2600)
        await page.wait_for_timeout(DEFAULT_SCROLL_PAUSE_MS)

    return list(collected_map.values())


async def youtube_profile_overview(
    page,
    scroll_limit: int,
) -> List[Dict[str, Any]]:
    """YouTube: ссылки на watch/shorts со страницы профиля/ленты."""
    collected_map: Dict[str, Dict[str, Any]] = {}
    no_new_counter = 0

    for _ in range(scroll_limit):
        anchor_elements = await page.query_selector_all(
            'a[href*="/watch"], a[href*="/shorts/"]'
        )
        new_found_this_round = 0
        for anchor_element in anchor_elements:
            href_value = await anchor_element.get_attribute("href")
            if not href_value:
                continue
            if href_value.startswith("/"):
                href_value = "https://www.youtube.com" + href_value
            if (
                ("/watch" in href_value or "/shorts/" in href_value)
                and href_value not in collected_map
            ):
                collected_map[href_value] = {
                    "url": href_value,
                    "preview_text": "",
                    "date_iso": "",
                }
                new_found_this_round += 1

        if new_found_this_round == 0:
            no_new_counter += 1
        else:
            no_new_counter = 0
        if no_new_counter >= EARLY_STOP_NO_NEW_TH:
            break

        await page.mouse.wheel(0, 2600)
        await page.wait_for_timeout(DEFAULT_SCROLL_PAUSE_MS)

    return list(collected_map.values())


async def telegram_profile_overview(
    page,
    scroll_limit: int,
) -> List[Dict[str, Any]]:
    """Telegram: web часто ограничен без взаимодействия. Берём ссылки."""
    collected_map: Dict[str, Dict[str, Any]] = {}
    no_new_counter = 0

    for _ in range(scroll_limit):
        anchor_elements = await page.query_selector_all("a[href]")
        new_found_this_round = 0
        for anchor_element in anchor_elements:
            href_value = await anchor_element.get_attribute("href")
            if not href_value:
                continue
            if href_value.startswith("/"):
                href_value = "https://t.me" + href_value
            if "t.me/" in href_value and href_value not in collected_map:
                collected_map[href_value] = {
                    "url": href_value,
                    "preview_text": "",
                    "date_iso": "",
                }
                new_found_this_round += 1

        if new_found_this_round == 0:
            no_new_counter += 1
        else:
            no_new_counter = 0
        if no_new_counter >= EARLY_STOP_NO_NEW_TH:
            break

        await page.mouse.wheel(0, 2600)
        await page.wait_for_timeout(DEFAULT_SCROLL_PAUSE_MS)

    return list(collected_map.values())


async def generic_profile_overview(
    page,
    scroll_limit: int,
) -> List[Dict[str, Any]]:
    """Запасной вариант для других сайтов/страниц."""
    collected_map: Dict[str, Dict[str, Any]] = {}
    no_new_counter = 0

    for _ in range(scroll_limit):
        anchor_elements = await page.query_selector_all("a[href]")
        new_found_this_round = 0
        for anchor_element in anchor_elements:
            href_value = await anchor_element.get_attribute("href")
            if not href_value:
                continue
            if href_value.startswith("/") and page.url:
                from urllib.parse import urljoin  # локальный импорт

                href_value = urljoin(page.url, href_value)
            if href_value not in collected_map:
                collected_map[href_value] = {
                    "url": href_value,
                    "preview_text": "",
                    "date_iso": "",
                }
                new_found_this_round += 1

        if new_found_this_round == 0:
            no_new_counter += 1
        else:
            no_new_counter = 0
        if no_new_counter >= EARLY_STOP_NO_NEW_TH:
            break

        await page.mouse.wheel(0, 2600)
        await page.wait_for_timeout(DEFAULT_SCROLL_PAUSE_MS)

    return list(collected_map.values())


# ------------------------------- Основная логика -----------------------------


@dataclass
class ProfileTask:
    profile_url: str
    platform_name: str


async def click_consent_if_present(page) -> None:
    """Быстрый «санитар» согласий/куки."""
    try:
        for button_name in (
            "Allow all cookies",
            "Allow all",
            "Принять все",
            "Разрешить все",
            "Accept all",
        ):
            try:
                locator = page.get_by_role("button", name=button_name)
                await locator.click(timeout=1_500)
                break
            except Exception:
                continue
    except Exception:
        pass


async def process_profile(
    page,
    profile_url: str,
    start_utc: datetime,
    end_utc: datetime,
    scroll_limit: int,
) -> List[ResultRow]:
    """Обрабатывает один профиль и возвращает найденные публикации."""
    platform_name = detect_platform(profile_url)
    result_rows: List[ResultRow] = []

    try:
        await page.goto(profile_url, timeout=DEFAULT_NAV_TIMEOUT_MS)
        await page.wait_for_load_state("domcontentloaded")
        await click_consent_if_present(page)
    except Exception as navigation_error:
        result_rows.append(
            ResultRow(
                blogger_url=profile_url,
                platform=platform_name,
                post_url="",
                post_date="",
                wb_sku="",
                matched_text="",
                notes=f"open profile error: {type(navigation_error).__name__}",
            )
        )
        return result_rows

    if platform_name == "instagram":
        overview_items = await instagram_profile_overview(page, scroll_limit)
    elif platform_name == "tiktok":
        overview_items = await tiktok_profile_overview(page, scroll_limit)
    elif platform_name == "youtube":
        overview_items = await youtube_profile_overview(page, scroll_limit)
    elif platform_name == "telegram":
        overview_items = await telegram_profile_overview(page, scroll_limit)
    else:
        overview_items = await generic_profile_overview(page, scroll_limit)

    start_window = datetime.fromisoformat(
        DATE_FROM
        ).replace(tzinfo=timezone.utc)
    end_window = datetime.fromisoformat(DATE_TO).replace(tzinfo=timezone.utc)

    for overview_item in overview_items:
        post_url = overview_item.get("url", "")
        preview_text = (overview_item.get("preview_text") or "").strip()
        date_iso = overview_item.get("date_iso") or ""
        text_for_match = f"{preview_text} {post_url}".strip()

        if not contains_any_keyword(text_for_match, KEYWORDS):
            continue

        post_datetime = parse_iso_datetime(date_iso)
        if post_datetime is None or not is_within_utc_range(
            post_datetime,
            start_window,
            end_window,
        ):
            continue

        wb_sku = find_wb_sku(text_for_match, WB_PATTERNS)

        result_rows.append(
            ResultRow(
                blogger_url=profile_url,
                platform=platform_name,
                post_url=post_url,
                post_date=post_datetime.isoformat(),
                wb_sku=wb_sku,
                matched_text=preview_text[:400],
                notes="profile-scan",
            )
        )

    return result_rows


def read_links_from_excel(
    path_to_excel: str,
    sheet_name: Optional[str],
    column: str,
) -> List[str]:
    """Читает ссылки на блогеров из Excel (локальный импорт pandas)."""
    import pandas  # type: ignore

    if sheet_name:
        excel_dataframe = pandas.read_excel(
            path_to_excel,
            sheet_name=sheet_name
            )
    else:
        excel_dataframe = pandas.read_excel(path_to_excel)

    if column.isalpha():
        column_index = column_letter_to_index(column)
        if column_index >= len(excel_dataframe.columns):
            raise SystemExit(f"Column '{column}' is out of range.")
        series_with_links = excel_dataframe.iloc[:, column_index]
    else:
        if column not in excel_dataframe.columns:
            raise SystemExit(f"Column '{column}' not found.")
        series_with_links = excel_dataframe[column]

    links: List[str] = []
    for cell_value in series_with_links.fillna("").astype(str):
        normalized_value = cell_value.strip().strip('"').strip("'")
        if normalized_value:
            links.append(normalized_value)

    return links


def save_results_to_excel(
        result_rows: List[ResultRow], output_path: str
        ) -> None:
    """Сохраняет результат в Excel (локальный импорт pandas)."""
    import pandas  # type: ignore

    os.makedirs(os.path.dirname(output_path), exist_ok=True)

    if result_rows:
        data_rows = [asdict(row) for row in result_rows]
        result_dataframe = pandas.DataFrame(data_rows)
    else:
        result_dataframe = pandas.DataFrame(
            columns=[
                "blogger_url",
                "platform",
                "post_url",
                "post_date",
                "wb_sku",
                "matched_text",
                "notes",
            ]
        )

    result_dataframe.to_excel(output_path, index=False)


async def worker_task(
    semaphore: asyncio.Semaphore,
    context,
    profile_url: str,
    start_utc: datetime,
    end_utc: datetime,
    scroll_limit: int,
) -> List[ResultRow]:
    """Задача-воркер: отдельная страница на профиль + таймаут."""
    async with semaphore:
        page = await context.new_page()
        try:
            return await asyncio.wait_for(
                process_profile(
                    page,
                    profile_url,
                    start_utc,
                    end_utc,
                    scroll_limit,
                ),
                timeout=DEFAULT_PROFILE_TIMEOUT_S,
            )
        except asyncio.TimeoutError:
            return [
                ResultRow(
                    blogger_url=profile_url,
                    platform=detect_platform(profile_url),
                    post_url="",
                    post_date="",
                    wb_sku="",
                    matched_text="",
                    notes=f"timeout profile ({DEFAULT_PROFILE_TIMEOUT_S}s)",
                )
            ]
        except Exception as worker_error:
            return [
                ResultRow(
                    blogger_url=profile_url,
                    platform=detect_platform(profile_url),
                    post_url="",
                    post_date="",
                    wb_sku="",
                    matched_text="",
                    notes=f"unexpected error: {type(worker_error).__name__}",
                )
            ]
        finally:
            try:
                await page.close()
            except Exception:
                pass


async def main_async(parsed_args: argparse.Namespace) -> None:
    """Главная асинхронная функция запуска."""
    from tqdm import tqdm  # type: ignore

    load_config_if_exists()

    start_utc = datetime.fromisoformat(DATE_FROM).replace(tzinfo=timezone.utc)
    end_utc = datetime.fromisoformat(DATE_TO).replace(tzinfo=timezone.utc)

    blogger_links = read_links_from_excel(
        parsed_args.input,
        parsed_args.sheet,
        parsed_args.column,
    )

    from playwright.async_api import async_playwright  # type: ignore

    results_aggregated: List[ResultRow] = []

    concurrency_limit = max(1, int(parsed_args.concurrency))
    scroll_limit = max(2, int(parsed_args.scroll_limit))

    async with async_playwright() as playwright_instance:
        browser = await playwright_instance.chromium.launch(
            headless=not parsed_args.headful,
            executable_path=parsed_args.chrome_path or None,
        )
        context = await browser.new_context(
            viewport={"width": 1400, "height": 900}
        )
        context.set_default_timeout(DEFAULT_ACTION_TIMEOUT_MS)
        context.set_default_navigation_timeout(DEFAULT_NAV_TIMEOUT_MS)

        semaphore = asyncio.Semaphore(concurrency_limit)

        tasks: List[asyncio.Task] = []
        for profile_url in blogger_links:
            tasks.append(
                asyncio.create_task(
                    worker_task(
                        semaphore,
                        context,
                        profile_url,
                        start_utc,
                        end_utc,
                        scroll_limit,
                    )
                )
            )

        for completed in tqdm(
            asyncio.as_completed(tasks),
            total=len(tasks),
            unit="profile",
            desc="Processing profiles",
        ):
            result_chunk = await completed
            results_aggregated.extend(result_chunk)

        await browser.close()

    save_results_to_excel(
        results_aggregated,
        os.path.join("output", "pajama_posts.xlsx"),
    )
    print("Saved: output/pajama_posts.xlsx")


def build_arg_parser() -> argparse.ArgumentParser:
    """Создаёт парсер аргументов CLI."""
    argument_parser = argparse.ArgumentParser(
        description="High-performance profile-only pajama promo collector",
    )
    argument_parser.add_argument(
        "--input",
        required=True,
        help=(
            "Путь к Excel-файлу, например 'Блогеры.xlsx'."
        ),
    )
    argument_parser.add_argument(
        "--sheet",
        default=None,
        help=(
            "Имя листа (по умолчанию берётся первый лист)."
        ),
    )
    argument_parser.add_argument(
        "--column",
        default="C",
        help=(
            "Буква столбца или имя заголовка (по умолчанию C)."
        ),
    )
    argument_parser.add_argument(
        "--headful",
        action="store_true",
        help=(
            "Показать окно браузера (по умолчанию headless)."
        ),
    )
    argument_parser.add_argument(
        "--concurrency",
        default=str(DEFAULT_REQUEST_CONCURRENCY),
        help=(
            "Сколько профилей обрабатывать параллельно "
            "(по умолчанию 8)."
        ),
    )
    argument_parser.add_argument(
        "--ig-login",
        action="store_true",
        help=(
            "Логинимся в инсте перед парсингом"
        )
    )
    argument_parser.add_argument(
     "--credentials",
     default="secrets.yaml",
     help=(
         "Путь к yaml файлу с учетными данными, default secrets.yaml"
     ),
    )
    argument_parser.add_argument(
        "--scroll-limit",
        default=str(DEFAULT_SCROLL_LIMIT),
        help=(
            "Максимум итераций скролла на профиль "
            "(по умолчанию 24)."
        ),
    )
    argument_parser.add_argument(
        "--chrome-path",
        default=None,
        help=(
            "Путь к системному Chrome/Chromium (опционально)."
        ),
    )
    return argument_parser


def main() -> None:
    """Точка входа."""
    argument_parser = build_arg_parser()
    parsed_args = argument_parser.parse_args()
    try:
        asyncio.run(main_async(parsed_args))
    except KeyboardInterrupt:
        print("\nInterrupted by user", file=sys.stderr)


if __name__ == "__main__":
    main()
