# хелперы для чтения секретов и логина
# добавлять в разделе вспомогалки

def load_credentials_from_yaml(credentials_path: str) -> tuple[str, str]:
    """
    Читает логин/пароль из YAML-файла.
    Формат:
      instagram:
        username: "LOGIN"
        password: "PASSWORD"
    """
    try:
        import yaml  # type: ignore
    except Exception as import_error:
        raise SystemExit(
            "[ERROR] pyyaml не установлен. Добавьте пyyaml в requirements и установите зависимости."
        ) from import_error

    import os

    absolute_path = os.path.abspath(os.path.expanduser(credentials_path))
    if not os.path.exists(absolute_path):
        raise SystemExit(f"[ERROR] credentials file not found: {absolute_path}")

    with open(absolute_path, "r", encoding="utf-8") as file_object:
        data = yaml.safe_load(file_object) or {}

    instagram_section = data.get("instagram") or {}
    username = (instagram_section.get("username") or "").strip()
    password = (instagram_section.get("password") or "").strip()

    if not username or not password:
        raise SystemExit(
            "[ERROR] secrets.yaml: заполните instagram.username и instagram.password."
        )

    return username, password


# и функция авторизации (поддерживает типовые страницы логина и пароль и сохраняет куки)
async def instagram_login_with_credentials(
    context,
    page,
    username: str,
    password: str,
    storage_state_path: str = "ig_storage_state.json",
) -> None:
    """
    Пытается залогиниться в Instagram:
    - переходит на страницу логина,
    - вводит логин/пароль,
    - кликает submit,
    - ждёт загрузку ленты/профиля,
    - сохраняет storage_state для повторного использования.
    """
    # если уже авторизованы — выходим
    try:
        await page.goto("https://www.instagram.com/", timeout=60_000)
        login_link_visible = await page.locator('a[href*="/accounts/login"]').first.is_visible(timeout=2000)
        if not login_link_visible:
            # уже в аккаунте
            await context.storage_state(path=storage_state_path)
            return
    except Exception:
        pass

    # на страницу логина
    await page.goto("https://www.instagram.com/accounts/login/", timeout=60_000)

    # иногда всплывает cookie-баннер
    try:
        for name_variant in (
            "Allow all cookies",
            "Allow all",
            "Accept all",
            "Принять все",
            "Разрешить все",
        ):
            try:
                await page.get_by_role("button", name=name_variant).click(timeout=1500)
                break
            except Exception:
                continue
    except Exception:
        pass

    # вводим учетку и сабмитим
    await page.fill('input[name="username"]', username, timeout=30_000)
    await page.fill('input[name="password"]', password, timeout=30_000)
    await page.click('button[type="submit"]', timeout=30_000)

    # ждём, пока пропадёт ссылка на логин и появится лента/профиль
    try:
        await page.wait_for_load_state("domcontentloaded", timeout=60_000)
        # простая эвристика: пропала ли ссылка на login?
        try:
            link_still_visible = await page.locator('a[href*="/accounts/login"]').first.is_visible(timeout=3000)
            if link_still_visible:
                # возможно, 2FA/капча — в этом случае выходим тихо
                return
        except Exception:
            pass
        await context.storage_state(path=storage_state_path)
    except Exception:
        # не падаем — просто продолжим без сохранения
        pass

# Вызов логина в main_async (минимальный патч)
# После создания context и page — и до запуска задач — добавь:

page = await context.new_page()
context.set_default_timeout(DEFAULT_ACTION_TIMEOUT_MS)
context.set_default_navigation_timeout(DEFAULT_NAV_TIMEOUT_MS)

# Авторизация, если запрошена флагом
if parsed_args.ig_login:
    username, password = load_credentials_from_yaml(parsed_args.credentials)
    await instagram_login_with_credentials(
        context=context,
        page=page,
        username=username,
        password=password,
        storage_state_path="ig_storage_state.json",
    )
