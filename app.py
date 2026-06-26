from __future__ import annotations

import os
import sqlite3
from datetime import datetime, timedelta, timezone
from functools import wraps
from pathlib import Path
from typing import Any, Callable, Optional

import jwt
try:
    from apscheduler.schedulers.background import BackgroundScheduler
except Exception:  
    BackgroundScheduler = None
from flask import Flask, make_response, redirect, render_template_string, request, url_for
from markupsafe import escape
from werkzeug.security import check_password_hash, generate_password_hash

APP_DIR = Path(__file__).resolve().parent
DB_PATH = APP_DIR / "social_shop.db"
JWT_SECRET = os.environ.get("JWT_SECRET", os.environ.get("SECRET_KEY", "dev-secret-key-change-me"))
JWT_COOKIE_NAME = "access_token"
JWT_EXPIRES_HOURS = int(os.environ.get("JWT_EXPIRES_HOURS", "8"))
COOKIE_SECURE = os.environ.get("COOKIE_SECURE", "0") == "1"

app = Flask(__name__)
app.secret_key = os.environ.get("SECRET_KEY", "dev-secret-key-change-me")



def get_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def q(sql: str, params: tuple = (), one: bool = False):
    with get_db() as conn:
        cur = conn.execute(sql, params)
        rows = cur.fetchall()
    return (rows[0] if rows else None) if one else rows


def exec_sql(sql: str, params: tuple = ()) -> None:
    with get_db() as conn:
        conn.execute(sql, params)
        conn.commit()


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def init_db() -> None:
    with get_db() as conn:
        cur = conn.cursor()
        cur.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT NOT NULL UNIQUE,
                display_name TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                is_admin INTEGER NOT NULL DEFAULT 0,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS settings (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                grant_amount INTEGER NOT NULL DEFAULT 100,
                grant_interval_days INTEGER NOT NULL DEFAULT 14,
                last_accrual TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP
            );

            CREATE TABLE IF NOT EXISTS categories (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL UNIQUE
            );

            CREATE TABLE IF NOT EXISTS products (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT NOT NULL,
                category_id INTEGER,
                price INTEGER NOT NULL CHECK (price >= 0),
                description TEXT NOT NULL DEFAULT '',
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (category_id) REFERENCES categories(id) ON DELETE SET NULL
            );

            CREATE TABLE IF NOT EXISTS ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id INTEGER NOT NULL,
                entry_type TEXT NOT NULL CHECK (entry_type IN ('grant', 'transfer_in', 'transfer_out', 'purchase')),
                amount INTEGER NOT NULL CHECK (amount > 0),
                source_user_id INTEGER,
                product_id INTEGER,
                comment TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL DEFAULT CURRENT_TIMESTAMP,
                FOREIGN KEY (user_id) REFERENCES users(id) ON DELETE CASCADE,
                FOREIGN KEY (source_user_id) REFERENCES users(id) ON DELETE SET NULL,
                FOREIGN KEY (product_id) REFERENCES products(id) ON DELETE SET NULL
            );
            """
        )

        cur.execute("SELECT COUNT(*) FROM settings")
        if cur.fetchone()[0] == 0:
            cur.execute(
                "INSERT INTO settings (id, grant_amount, grant_interval_days, last_accrual) VALUES (1, 100, 14, ?)",
                (now_iso(),),
            )

        cur.execute("SELECT COUNT(*) FROM users")
        if cur.fetchone()[0] == 0:
            demo_users = [
                ("admin", "Admin", 1, "Admin123!"),
                ("alice", "Alice", 0, "Alice123!"),
                ("bob", "Bob", 0, "Bob123!"),
                ("charlie", "Charlie", 0, "Charlie123!"),
                ("diana", "Diana", 0, "Diana123!"),
            ]
            cur.executemany(
                "INSERT INTO users (username, display_name, is_admin, password_hash) VALUES (?, ?, ?, ?)",
                [(u, n, a, generate_password_hash(pw)) for u, n, a, pw in demo_users],
            )

        cur.execute("SELECT COUNT(*) FROM categories")
        if cur.fetchone()[0] == 0:
            categories = [(c,) for c in ["Книги", "Канцелярия", "Гаджеты", "Подарки", "Сертификаты"]]
            cur.executemany("INSERT INTO categories (name) VALUES (?)", categories)

        cur.execute("SELECT COUNT(*) FROM products")
        if cur.fetchone()[0] == 0:
            cat = {row[1]: row[0] for row in cur.execute("SELECT id, name FROM categories")}
            products = [
                ("Электронная книга", cat["Книги"], 150, "Подписка или доступ к электронной книге"),
                ("Набор маркеров", cat["Канцелярия"], 80, "Набор для заметок и схем"),
                ("Беспроводная мышь", cat["Гаджеты"], 220, "Удобная мышь для работы"),
                ("Термокружка", cat["Подарки"], 140, "Практичный подарок для офиса"),
                ("Сертификат на кофе", cat["Сертификаты"], 120, "Подарочный сертификат"),
                ("Пауэрбанк", cat["Гаджеты"], 300, "Портативная зарядка"),
                ("Плед", cat["Подарки"], 260, "Уютный офисный плед"),
                ("Блокнот премиум", cat["Канцелярия"], 95, "Плотная бумага и твёрдая обложка"),
            ]
            cur.executemany(
                "INSERT INTO products (name, category_id, price, description) VALUES (?, ?, ?, ?)",
                products,
            )

        conn.commit()


def grant_settings():
    return q("SELECT * FROM settings WHERE id = 1", one=True)


def balance_summary(user_id: int) -> dict[str, int]:
    grant = q("SELECT COALESCE(SUM(amount), 0) AS s FROM ledger WHERE user_id = ? AND entry_type = 'grant'", (user_id,), one=True)["s"]
    incoming = q("SELECT COALESCE(SUM(amount), 0) AS s FROM ledger WHERE user_id = ? AND entry_type = 'transfer_in'", (user_id,), one=True)["s"]
    outgoing = q("SELECT COALESCE(SUM(amount), 0) AS s FROM ledger WHERE user_id = ? AND entry_type = 'transfer_out'", (user_id,), one=True)["s"]
    purchases = q("SELECT COALESCE(SUM(amount), 0) AS s FROM ledger WHERE user_id = ? AND entry_type = 'purchase'", (user_id,), one=True)["s"]
    active = incoming - outgoing - purchases
    total = grant + incoming - outgoing - purchases
    return {"grant": grant, "incoming": incoming, "outgoing": outgoing, "purchases": purchases, "active": active, "total": total}

def issue_token(user_row) -> str:
    payload = {
        "sub": str(user_row["id"]),
        "username": user_row["username"],
        "role": "admin" if user_row["is_admin"] else "user",
        "iat": datetime.now(timezone.utc),
        "exp": datetime.now(timezone.utc) + timedelta(hours=JWT_EXPIRES_HOURS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm="HS256")


def decode_token(token: str) -> Optional[dict[str, Any]]:
    try:
        return jwt.decode(token, JWT_SECRET, algorithms=["HS256"])
    except Exception:
        return None


def current_user():
    token = request.cookies.get(JWT_COOKIE_NAME)
    if not token:
        return None
    payload = decode_token(token)
    if not payload:
        return None
    try:
        user_id = int(payload.get("sub", "0"))
    except ValueError:
        return None
    return q("SELECT * FROM users WHERE id = ?", (user_id,), one=True)


def login_required(view: Callable):
    @wraps(view)
    def wrapper(*args, **kwargs):
        if current_user() is None:
            return redirect(url_for("login", next=request.path))
        return view(*args, **kwargs)

    return wrapper


def admin_required(view: Callable):
    @wraps(view)
    @login_required
    def wrapper(*args, **kwargs):
        user = current_user()
        if not user or not user["is_admin"]:
            return render_page("Доступ запрещён", "<div class='alert alert-danger card-soft'>Страница доступна только администратору.</div>")
        return view(*args, **kwargs)

    return wrapper


def auto_accrue_if_due() -> None:
    st = grant_settings()
    if not st:
        return
    last = datetime.fromisoformat(st["last_accrual"]).astimezone(timezone.utc)
    interval = timedelta(days=int(st["grant_interval_days"]))
    if datetime.now(timezone.utc) - last < interval:
        return
    grant_all_users()


def grant_all_users() -> None:
    st = grant_settings()
    if not st:
        return
    amount = int(st["grant_amount"])
    users = q("SELECT id FROM users")
    with get_db() as conn:
        for u in users:
            conn.execute(
                "INSERT INTO ledger (user_id, entry_type, amount, comment, created_at) VALUES (?, 'grant', ?, 'Плановое начисление', ?)",
                (u["id"], amount, now_iso()),
            )
        conn.execute("UPDATE settings SET last_accrual = ? WHERE id = 1", (now_iso(),))
        conn.commit()




BASE_TMPL = """
<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>{{ title }}</title>
  <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
  <style>
    body { background: #f6f7fb; }
    .card-soft { border: 0; box-shadow: 0 8px 24px rgba(20,20,43,.08); }
    .badge-soft { background: #eef2ff; color: #4f46e5; }
    .muted-small { color: #6c757d; font-size: .93rem; }
    .table > :not(caption) > * > * { vertical-align: middle; }
    .nav-pills .nav-link.active { background: #4f46e5; }
  </style>
</head>
<body>
<nav class="navbar navbar-expand-lg bg-white border-bottom">
  <div class="container">
    <a class="navbar-brand fw-semibold" href="{{ url_for('index') }}">Social Shop</a>
    <div class="ms-auto d-flex gap-2 align-items-center flex-wrap">
      <span class="small text-muted">{{ user['display_name'] }}{% if user['is_admin'] %} · admin{% endif %}</span>
      <a class="btn btn-sm btn-outline-secondary" href="{{ url_for('index') }}">Магазин</a>
      <a class="btn btn-sm btn-outline-secondary" href="{{ url_for('transfer_page') }}">Перевод</a>
      <a class="btn btn-sm btn-outline-secondary" href="{{ url_for('history') }}">История</a>
      {% if user['is_admin'] %}
      <a class="btn btn-sm btn-primary" href="{{ url_for('admin') }}">Админ</a>
      {% endif %}
      <a class="btn btn-sm btn-outline-danger" href="{{ url_for('logout') }}">Выйти</a>
    </div>
  </div>
</nav>

<main class="container py-4">
  {% if flash %}
    <div class="alert alert-info card-soft">{{ flash }}</div>
  {% endif %}
  {{ body | safe }}
</main>
</body>
</html>
"""

LOGIN_TMPL = """
<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Вход в Social Shop</title>
  <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
  <style>
    body { min-height: 100vh; background: #f6f7fb; }
    .card-soft { border: 0; box-shadow: 0 8px 24px rgba(20,20,43,.08); }
  </style>
</head>
<body class="d-flex align-items-center">
  <div class="container" style="max-width: 480px;">
    <div class="card card-soft">
      <div class="card-body p-4">

        <h3 class="mb-1">Авторизация</h3>
        <p class="text-muted mb-4">
          Введите логин и пароль для входа в систему.
        </p>

        {% if error %}
          <div class="alert alert-danger">
            {{ error }}
          </div>
        {% endif %}

        <form method="post" class="d-grid gap-3">

          <div>
            <label class="form-label">Логин</label>
            <input
              name="username"
              class="form-control"
              autocomplete="username"
              required
            >
          </div>

          <div>
            <label class="form-label">Пароль</label>
            <input
              type="password"
              name="password"
              class="form-control"
              autocomplete="current-password"
              required
            >
          </div>

          <button class="btn btn-primary">
            Войти
          </button>

        </form>

        <hr>

        <div class="text-center">
          <a href="/register">
            Создать аккаунт
          </a>
        </div>

        <hr>

        <div class="small text-muted">
          Демонстрационные данные:

          <div>admin / Admin123!</div>
          <div>alice / Alice123!</div>
          <div>bob / Bob123!</div>
          <div>charlie / Charlie123!</div>
          <div>diana / Diana123!</div>
        </div>

      </div>
    </div>
  </div>
</body>
</html>
"""
REGISTER_TMPL = """
<!doctype html>
<html lang="ru">
<head>
  <meta charset="utf-8">
  <title>Регистрация</title>
  <link href="https://cdn.jsdelivr.net/npm/bootstrap@5.3.3/dist/css/bootstrap.min.css" rel="stylesheet">
</head>
<body class="d-flex align-items-center" style="min-height:100vh;background:#f6f7fb;">
<div class="container" style="max-width:500px;">
  <div class="card">
    <div class="card-body">
      <h3>Регистрация</h3>

      {% if error %}
        <div class="alert alert-danger">{{ error }}</div>
      {% endif %}

      <form method="post">
        <div class="mb-3">
          <label>Логин</label>
          <input name="username" class="form-control" required>
        </div>

        <div class="mb-3">
          <label>Отображаемое имя</label>
          <input name="display_name" class="form-control" required>
        </div>

        <div class="mb-3">
          <label>Пароль</label>
          <input type="password" name="password" class="form-control" required>
        </div>

        <div class="mb-3">
          <label>Подтверждение пароля</label>
          <input type="password" name="password2" class="form-control" required>
        </div>

        <button class="btn btn-primary w-100">
          Зарегистрироваться
        </button>
      </form>

      <hr>

      <a href="{{ url_for('login') }}">
        Уже есть аккаунт? Войти
      </a>
    </div>
  </div>
</div>
</body>
</html>
"""


def render_page(title: str, body: str, flash: str | None = None):
    user = current_user()
    if not user:
        return redirect(url_for("login"))
    return render_template_string(BASE_TMPL, title=title, body=body, flash=flash, user=user)



@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        username = request.form.get("username", "").strip().lower()
        password = request.form.get("password", "")
        user = q("SELECT * FROM users WHERE username = ?", (username,), one=True)
        if not user or not check_password_hash(user["password_hash"], password):
            return render_template_string(LOGIN_TMPL, error="Неверный логин или пароль.")
        token = issue_token(user)
        resp = make_response(redirect(url_for("index")))
        resp.set_cookie(
            JWT_COOKIE_NAME,
            token,
            httponly=True,
            samesite="Lax",
            secure=COOKIE_SECURE,
            max_age=JWT_EXPIRES_HOURS * 3600,
        )
        return resp
    return render_template_string(LOGIN_TMPL, error=None)


@app.route("/logout")
def logout():
    resp = make_response(redirect(url_for("login")))
    resp.delete_cookie(JWT_COOKIE_NAME)
    return resp
@app.route("/register", methods=["GET", "POST"])
def register():

    if request.method == "POST":

        username = request.form.get("username", "").strip().lower()
        display_name = request.form.get("display_name", "").strip()
        password = request.form.get("password", "")
        password2 = request.form.get("password2", "")

        if len(username) < 3:
            return render_template_string(
                REGISTER_TMPL,
                error="Логин должен содержать минимум 3 символа."
            )

        if len(password) < 8:
            return render_template_string(
                REGISTER_TMPL,
                error="Пароль должен содержать минимум 8 символов."
            )

        if password != password2:
            return render_template_string(
                REGISTER_TMPL,
                error="Пароли не совпадают."
            )

        exists = q(
            "SELECT id FROM users WHERE username = ?",
            (username,),
            one=True
        )

        if exists:
            return render_template_string(
                REGISTER_TMPL,
                error="Пользователь уже существует."
            )

        password_hash = generate_password_hash(password)

        exec_sql(
            """
            INSERT INTO users
            (
                username,
                display_name,
                password_hash,
                is_admin
            )
            VALUES (?, ?, ?, 0)
            """,
            (
                username,
                display_name,
                password_hash
            )
        )

        return redirect(url_for("login"))

    return render_template_string(
        REGISTER_TMPL,
        error=None
    )


@app.route("/")
@login_required
def index():
    auto_accrue_if_due()
    user = current_user()
    cats = q("SELECT * FROM categories ORDER BY name")
    cat_id = request.args.get("category", type=int)
    search = request.args.get("q", "").strip()

    params: list[Any] = []
    where = "WHERE p.is_active = 1"
    if cat_id:
        where += " AND p.category_id = ?"
        params.append(cat_id)
    if search:
        where += " AND (p.name LIKE ? OR p.description LIKE ?)"
        params.extend([f"%{search}%", f"%{search}%"])

    products = q(
        f"""
        SELECT p.*, c.name AS category_name
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        {where}
        ORDER BY p.created_at DESC, p.id DESC
        """,
        tuple(params),
    )
    bal = balance_summary(user["id"])
    body = render_template_string(
        """
        <div class="row g-4">
          <div class="col-lg-4">
            <div class="card card-soft">
              <div class="card-body">
                <h4 class="mb-1">Добро пожаловать, {{ user['display_name'] }}</h4>
                <div class="muted-small mb-3">Социальная валюта и магазин подарков</div>
                <div class="p-3 rounded-3 bg-light mb-3">
                  <div><strong>Изначально начислено:</strong> {{ bal['grant'] }}</div>
                  <div><strong>Активный баланс:</strong> {{ bal['active'] }}</div>
                  <div><strong>Всего на счету:</strong> {{ bal['total'] }}</div>
                </div>
                <div class="small text-muted">
                  По условиям кейса тратить можно только валюту, полученную от других пользователей.
                </div>
              </div>
            </div>

            <div class="card card-soft mt-4">
              <div class="card-body">
                <h5>Фильтры</h5>
                <form method="get" class="d-grid gap-2">
                  <input name="q" class="form-control" placeholder="Поиск" value="{{ request.args.get('q', '') }}">
                  <select name="category" class="form-select">
                    <option value="">Все категории</option>
                    {% for c in cats %}
                      <option value="{{ c['id'] }}" {% if request.args.get('category', type=int) == c['id'] %}selected{% endif %}>{{ c['name'] }}</option>
                    {% endfor %}
                  </select>
                  <button class="btn btn-primary">Применить</button>
                </form>
              </div>
            </div>
          </div>

          <div class="col-lg-8">
            <div class="d-flex align-items-center justify-content-between mb-3">
              <div>
                <h3 class="mb-0">Каталог товаров</h3>
                <div class="muted-small">Товары доступны к покупке только с активного счета</div>
              </div>
              <a href="{{ url_for('transfer_page') }}" class="btn btn-outline-primary">Перевести валюту</a>
            </div>

            <div class="row row-cols-1 row-cols-md-2 g-3">
              {% for p in products %}
              <div class="col">
                <div class="card card-soft h-100">
                  <div class="card-body d-flex flex-column">
                    <div class="d-flex justify-content-between align-items-start gap-2">
                      <div>
                        <h5 class="card-title mb-1">{{ p['name'] }}</h5>
                        <span class="badge badge-soft">{{ p['category_name'] or 'Без категории' }}</span>
                      </div>
                      <div class="fs-5 fw-bold">{{ p['price'] }}</div>
                    </div>
                    <p class="card-text mt-3 flex-grow-1">{{ p['description'] }}</p>
                    <div class="d-flex justify-content-between align-items-center">
                      <a class="btn btn-sm btn-outline-secondary" href="{{ url_for('product_detail', product_id=p['id']) }}">Подробнее</a>
                      <form method="post" action="{{ url_for('buy_product', product_id=p['id']) }}">
                        <button class="btn btn-sm btn-primary">Купить</button>
                      </form>
                    </div>
                  </div>
                </div>
              </div>
              {% endfor %}
            </div>
          </div>
        </div>
        """,
        user=user,
        bal=bal,
        cats=cats,
        products=products,
        request=request,
    )
    return render_page("Social Shop", body)


@app.route("/product/<int:product_id>")
@login_required
def product_detail(product_id: int):
    auto_accrue_if_due()
    p = q(
        """
        SELECT p.*, c.name AS category_name
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        WHERE p.id = ?
        """,
        (product_id,),
        one=True,
    )
    if not p:
        return redirect(url_for("index"))
    body = render_template_string(
        """
        <div class="card card-soft">
          <div class="card-body">
            <div class="d-flex justify-content-between align-items-start">
              <div>
                <h3 class="mb-1">{{ p['name'] }}</h3>
                <div class="muted-small">{{ p['category_name'] or 'Без категории' }}</div>
              </div>
              <div class="fs-4 fw-bold">{{ p['price'] }}</div>
            </div>
            <p class="mt-3">{{ p['description'] }}</p>
            <form method="post" action="{{ url_for('buy_product', product_id=p['id']) }}">
              <button class="btn btn-primary">Купить</button>
              <a href="{{ url_for('index') }}" class="btn btn-outline-secondary ms-2">Назад</a>
            </form>
          </div>
        </div>
        """,
        p=p,
    )
    return render_page(p["name"], body)


@app.route("/buy/<int:product_id>", methods=["POST"])
@login_required
def buy_product(product_id: int):
    user = current_user()
    product = q("SELECT * FROM products WHERE id = ? AND is_active = 1", (product_id,), one=True)
    if not product:
        return render_page("Ошибка", "<div class='alert alert-danger card-soft'>Товар не найден.</div>")
    bal = balance_summary(user["id"])
    price = int(product["price"])
    if bal["active"] < price:
        return render_page(
            "Недостаточно средств",
            f"<div class='alert alert-warning card-soft'>Для покупки товара «{escape(product['name'])}» нужен активный баланс {price}, а у вас {bal['active']}.</div><a href='{url_for('index')}' class='btn btn-primary'>Вернуться в магазин</a>",
        )

    exec_sql(
        "INSERT INTO ledger (user_id, entry_type, amount, product_id, comment, created_at) VALUES (?, 'purchase', ?, ?, ?, ?)",
        (user["id"], price, product_id, f"Покупка товара: {product['name']}", now_iso()),
    )
    return render_page(
        "Покупка выполнена",
        f"<div class='alert alert-success card-soft'>Товар «{escape(product['name'])}» успешно куплен за {price}.</div><a href='{url_for('index')}' class='btn btn-primary'>Назад в магазин</a>",
    )


@app.route("/transfer", methods=["GET", "POST"])
@login_required
def transfer_page():
    auto_accrue_if_due()
    user = current_user()
    users = q("SELECT * FROM users WHERE id != ? ORDER BY display_name", (user["id"],))
    bal = balance_summary(user["id"])
    flash = None

    if request.method == "POST":
        to_user_id = int(request.form["to_user_id"])
        amount = int(request.form["amount"])
        comment = request.form.get("comment", "").strip()
        recipient = q("SELECT * FROM users WHERE id = ?", (to_user_id,), one=True)

        if amount <= 0:
            flash = "Сумма перевода должна быть положительной."
        elif not recipient:
            flash = "Получатель не найден."
        elif bal["active"] < amount:
            flash = f"Недостаточно активного баланса. Доступно: {bal['active']}."
        else:
            with get_db() as conn:
                conn.execute(
                    "INSERT INTO ledger (user_id, entry_type, amount, source_user_id, comment, created_at) VALUES (?, 'transfer_out', ?, ?, ?, ?)",
                    (user["id"], amount, recipient["id"], comment or "Перевод пользователю", now_iso()),
                )
                conn.execute(
                    "INSERT INTO ledger (user_id, entry_type, amount, source_user_id, comment, created_at) VALUES (?, 'transfer_in', ?, ?, ?, ?)",
                    (recipient["id"], amount, user["id"], comment or "Получен перевод", now_iso()),
                )
                conn.commit()
            return render_page(
                "Перевод выполнен",
                f"<div class='alert alert-success card-soft'>Перевод {amount} пользователю {escape(recipient['display_name'])} выполнен.</div><a href='{url_for('history')}' class='btn btn-primary'>Открыть историю</a>",
            )

    body = render_template_string(
        """
        <div class="row g-4">
          <div class="col-lg-4">
            <div class="card card-soft">
              <div class="card-body">
                <h4 class="mb-2">Перевод валюты</h4>
                <div class="muted-small mb-3">Переводы считаются расходом активного баланса.</div>
                <div class="p-3 rounded-3 bg-light">
                  <div><strong>Активный баланс:</strong> {{ bal['active'] }}</div>
                  <div><strong>Изначально начислено:</strong> {{ bal['grant'] }}</div>
                </div>
                {% if flash %}
                  <div class="alert alert-warning mt-3 mb-0">{{ flash }}</div>
                {% endif %}
              </div>
            </div>
          </div>
          <div class="col-lg-8">
            <div class="card card-soft">
              <div class="card-body">
                <form method="post" class="row g-3">
                  <div class="col-md-6">
                    <label class="form-label">Получатель</label>
                    <select name="to_user_id" class="form-select">
                      {% for u in users %}
                        <option value="{{ u['id'] }}">{{ u['display_name'] }}</option>
                      {% endfor %}
                    </select>
                  </div>
                  <div class="col-md-6">
                    <label class="form-label">Сумма</label>
                    <input type="number" min="1" name="amount" class="form-control" required>
                  </div>
                  <div class="col-12">
                    <label class="form-label">Комментарий</label>
                    <input name="comment" class="form-control" placeholder="Например: спасибо за помощь">
                  </div>
                  <div class="col-12">
                    <button class="btn btn-primary">Отправить перевод</button>
                  </div>
                </form>
              </div>
            </div>
          </div>
        </div>
        """,
        users=users,
        bal=bal,
        flash=flash,
    )
    return render_page("Перевод", body)


@app.route("/history")
@login_required
def history():
    user = current_user()
    rows = q(
        """
        SELECT l.*, u1.display_name AS user_name, u2.display_name AS source_name, p.name AS product_name
        FROM ledger l
        LEFT JOIN users u1 ON u1.id = l.user_id
        LEFT JOIN users u2 ON u2.id = l.source_user_id
        LEFT JOIN products p ON p.id = l.product_id
        WHERE l.user_id = ?
        ORDER BY l.created_at DESC, l.id DESC
        """,
        (user["id"],),
    )
    bal = balance_summary(user["id"])
    body = render_template_string(
        """
        <div class="card card-soft">
          <div class="card-body">
            <h3 class="mb-3">История операций</h3>
            <div class="row g-3 mb-4">
              <div class="col-md-3"><div class="p-3 bg-light rounded-3"><div class="text-muted small">Начислено</div><div class="fs-5 fw-bold">{{ bal['grant'] }}</div></div></div>
              <div class="col-md-3"><div class="p-3 bg-light rounded-3"><div class="text-muted small">Получено</div><div class="fs-5 fw-bold">{{ bal['incoming'] }}</div></div></div>
              <div class="col-md-3"><div class="p-3 bg-light rounded-3"><div class="text-muted small">Отправлено</div><div class="fs-5 fw-bold">{{ bal['outgoing'] }}</div></div></div>
              <div class="col-md-3"><div class="p-3 bg-light rounded-3"><div class="text-muted small">Покупки</div><div class="fs-5 fw-bold">{{ bal['purchases'] }}</div></div></div>
            </div>
            <div class="table-responsive">
              <table class="table table-hover">
                <thead>
                  <tr>
                    <th>Дата</th>
                    <th>Тип</th>
                    <th>Сумма</th>
                    <th>Источник</th>
                    <th>Комментарий</th>
                  </tr>
                </thead>
                <tbody>
                {% for r in rows %}
                  <tr>
                    <td class="text-nowrap">{{ r['created_at'] }}</td>
                    <td>{{ r['entry_type'] }}</td>
                    <td>{{ r['amount'] }}</td>
                    <td>
                      {% if r['entry_type'] == 'transfer_in' or r['entry_type'] == 'transfer_out' %}
                        {{ r['source_name'] or '—' }}
                      {% elif r['entry_type'] == 'purchase' %}
                        {{ r['product_name'] or '—' }}
                      {% else %}
                        Система
                      {% endif %}
                    </td>
                    <td>{{ r['comment'] }}</td>
                  </tr>
                {% endfor %}
                </tbody>
              </table>
            </div>
          </div>
        </div>
        """,
        rows=rows,
        bal=bal,
    )
    return render_page("История", body)


@app.route("/admin", methods=["GET", "POST"])
@admin_required
def admin():
    if request.method == "POST":
        grant_amount = int(request.form.get("grant_amount", 100))
        interval_days = int(request.form.get("grant_interval_days", 14))
        exec_sql("UPDATE settings SET grant_amount = ?, grant_interval_days = ? WHERE id = 1", (grant_amount, interval_days))
        flash = "Настройки сохранены."
    else:
        flash = None

    st = grant_settings()
    categories = q("SELECT * FROM categories ORDER BY name")
    products = q(
        """
        SELECT p.*, c.name AS category_name
        FROM products p
        LEFT JOIN categories c ON c.id = p.category_id
        ORDER BY p.id DESC
        """
    )
    users = q("SELECT * FROM users ORDER BY is_admin DESC, display_name ASC")
    body = render_template_string(
        """
        <div class="row g-4">
          <div class="col-lg-4">
            <div class="card card-soft mb-4">
              <div class="card-body">
                <h4>Настройки валюты</h4>
                <form method="post" class="d-grid gap-2">
                  <label class="form-label">Начисление каждому пользователю</label>
                  <input type="number" name="grant_amount" class="form-control" min="1" value="{{ st['grant_amount'] }}">
                  <label class="form-label">Интервал начисления (дни)</label>
                  <input type="number" name="grant_interval_days" class="form-control" min="1" value="{{ st['grant_interval_days'] }}">
                  <button class="btn btn-primary">Сохранить</button>
                </form>
                <hr>
                <form method="post" action="{{ url_for('accrue_now') }}">
                  <button class="btn btn-outline-success w-100">Начислить сейчас всем</button>
                </form>
              </div>
            </div>

            <div class="card card-soft">
              <div class="card-body">
                <h5>Добавить категорию</h5>
                <form method="post" action="{{ url_for('add_category') }}" class="d-grid gap-2">
                  <input name="name" class="form-control" placeholder="Название категории">
                  <button class="btn btn-outline-primary">Добавить</button>
                </form>
              </div>
            </div>
          </div>

          <div class="col-lg-8">
            <div class="card card-soft mb-4">
              <div class="card-body">
                <h5>Добавить товар</h5>
                <form method="post" action="{{ url_for('add_product') }}" class="row g-2">
                  <div class="col-md-4"><input name="name" class="form-control" placeholder="Название" required></div>
                  <div class="col-md-2"><input name="price" type="number" class="form-control" placeholder="Цена" required></div>
                  <div class="col-md-3">
                    <select name="category_id" class="form-select">
                      <option value="">Без категории</option>
                      {% for c in categories %}
                        <option value="{{ c['id'] }}">{{ c['name'] }}</option>
                      {% endfor %}
                    </select>
                  </div>
                  <div class="col-md-3"><button class="btn btn-primary w-100">Добавить</button></div>
                  <div class="col-12"><textarea name="description" class="form-control" placeholder="Описание" rows="2"></textarea></div>
                </form>
              </div>
            </div>

            <div class="card card-soft">
              <div class="card-body">
                <h5 class="mb-3">Товары</h5>
                <div class="table-responsive">
                  <table class="table table-sm">
                    <thead><tr><th>Название</th><th>Категория</th><th>Цена</th><th>Статус</th><th></th></tr></thead>
                    <tbody>
                      {% for p in products %}
                        <tr>
                          <td>{{ p['name'] }}</td>
                          <td>{{ p['category_name'] or '—' }}</td>
                          <td>{{ p['price'] }}</td>
                          <td>{{ 'активен' if p['is_active'] else 'скрыт' }}</td>
                          <td class="text-end">
                            <form method="post" action="{{ url_for('toggle_product', product_id=p['id']) }}" class="d-inline">
                              <button class="btn btn-sm btn-outline-secondary">{{ 'Скрыть' if p['is_active'] else 'Показать' }}</button>
                            </form>
                            <form method="post" action="{{ url_for('delete_product', product_id=p['id']) }}" class="d-inline" onsubmit="return confirm('Удалить товар?')">
                              <button class="btn btn-sm btn-outline-danger">Удалить</button>
                            </form>
                          </td>
                        </tr>
                      {% endfor %}
                    </tbody>
                  </table>
                </div>
              </div>
            </div>

            <div class="card card-soft mt-4">
              <div class="card-body">
                <h5>Пользователи</h5>
                <p class="muted-small mb-2">Создана базовая система учётных записей с хэшированием паролей и входом по JWT.</p>
                <ul class="list-group list-group-flush">
                  {% for u in users %}
                    <li class="list-group-item d-flex justify-content-between">
                      <span>{{ u['display_name'] }} <span class="text-muted small">(@{{ u['username'] }})</span></span>
                      <span class="badge text-bg-secondary">{{ 'admin' if u['is_admin'] else 'user' }}</span>
                    </li>
                  {% endfor %}
                </ul>
              </div>
            </div>
          </div>
        </div>
        """,
        st=st,
        categories=categories,
        products=products,
        users=users,
    )
    return render_page("Админ-панель", body, flash)


@app.route("/admin/accrue", methods=["POST"])
@admin_required
def accrue_now():
    grant_all_users()
    return redirect(url_for("admin"))


@app.route("/admin/category/add", methods=["POST"])
@admin_required
def add_category():
    name = request.form.get("name", "").strip()
    if name:
        try:
            exec_sql("INSERT INTO categories (name) VALUES (?)", (name,))
        except sqlite3.IntegrityError:
            pass
    return redirect(url_for("admin"))


@app.route("/admin/product/add", methods=["POST"])
@admin_required
def add_product():
    name = request.form.get("name", "").strip()
    price = int(request.form.get("price", 0))
    category_id = request.form.get("category_id") or None
    description = request.form.get("description", "").strip()
    if name and price >= 0:
        exec_sql(
            "INSERT INTO products (name, category_id, price, description) VALUES (?, ?, ?, ?)",
            (name, category_id, price, description),
        )
    return redirect(url_for("admin"))


@app.route("/admin/product/<int:product_id>/toggle", methods=["POST"])
@admin_required
def toggle_product(product_id: int):
    exec_sql("UPDATE products SET is_active = CASE WHEN is_active = 1 THEN 0 ELSE 1 END WHERE id = ?", (product_id,))
    return redirect(url_for("admin"))


@app.route("/admin/product/<int:product_id>/delete", methods=["POST"])
@admin_required
def delete_product(product_id: int):
    exec_sql("DELETE FROM products WHERE id = ?", (product_id,))
    return redirect(url_for("admin"))



scheduler = BackgroundScheduler(daemon=True) if BackgroundScheduler else None


def scheduled_job():
    with app.app_context():
        init_db()
        auto_accrue_if_due()


def start_scheduler():
    if scheduler is None:
        return
    if not scheduler.running:
        scheduler.add_job(scheduled_job, "interval", minutes=10, id="auto_accrue", replace_existing=True)
        scheduler.start()


if __name__ == "__main__":
    init_db()
    start_scheduler()
    app.run(debug=True, host="0.0.0.0", port=5000)
