"""Banco SQLite: conexão, migrações, criação das tabelas e auditoria."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
import os
import re
import sqlite3
from typing import Any
import uuid

from jdrel.config import DB_PATH, log, utc_now
from jdrel.security import hash_password, verify_password
from jdrel.utils import safe_json

def fold(text: str | None) -> str:
    """Texto para comparar nomes: sem espaços sobrando e sem diferenciar
    maiúsculas, também com acento (o NOCASE do SQLite só vale para A-Z)."""
    return " ".join((text or "").split()).casefold()


@contextmanager
def db():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    conn.create_function("fold", 1, fold, deterministic=True)
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute("PRAGMA synchronous = NORMAL")

    try:
        yield conn
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()


def _migration_1_transcript_segments(conn: sqlite3.Connection) -> None:
    """Segmentos da transcrição em tabela própria (inserção incremental)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS transcript_segments (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attendance_id TEXT NOT NULL
                REFERENCES attendances(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            start REAL NOT NULL DEFAULT 0,
            "end" REAL,
            text TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_segments_attendance
        ON transcript_segments(attendance_id, start);
        """
    )

    rows = conn.execute(
        "SELECT id, transcript_json FROM attendances "
        "WHERE transcript_json NOT IN ('', '[]')"
    ).fetchall()

    for row in rows:
        segments = safe_json(row["transcript_json"], [])

        if isinstance(segments, list):
            insert_segments(conn, row["id"], segments)

    conn.execute("UPDATE attendances SET transcript_json = '[]'")


def _migration_2_knowledge_fts(conn: sqlite3.Connection) -> None:
    """Índice de texto completo (FTS5) da base de conhecimento."""
    conn.executescript(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS knowledge_fts USING fts5(
            title,
            body,
            content='knowledge_docs',
            content_rowid='rowid',
            tokenize='unicode61 remove_diacritics 2'
        );

        CREATE TRIGGER IF NOT EXISTS knowledge_docs_ai
        AFTER INSERT ON knowledge_docs BEGIN
            INSERT INTO knowledge_fts(rowid, title, body)
            VALUES (new.rowid, new.title, new.body);
        END;

        CREATE TRIGGER IF NOT EXISTS knowledge_docs_ad
        AFTER DELETE ON knowledge_docs BEGIN
            INSERT INTO knowledge_fts(knowledge_fts, rowid, title, body)
            VALUES ('delete', old.rowid, old.title, old.body);
        END;

        CREATE TRIGGER IF NOT EXISTS knowledge_docs_au
        AFTER UPDATE ON knowledge_docs BEGIN
            INSERT INTO knowledge_fts(knowledge_fts, rowid, title, body)
            VALUES ('delete', old.rowid, old.title, old.body);
            INSERT INTO knowledge_fts(rowid, title, body)
            VALUES (new.rowid, new.title, new.body);
        END;

        INSERT INTO knowledge_fts(knowledge_fts) VALUES ('rebuild');
        """
    )


def _migration_3_audio_chunks(conn: sqlite3.Connection) -> None:
    """Registro de cada trecho de áudio, para transcrever depois os que faltarem."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS audio_chunks (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            attendance_id TEXT NOT NULL
                REFERENCES attendances(id) ON DELETE CASCADE,
            source TEXT NOT NULL,
            chunk_index INTEGER NOT NULL DEFAULT 0,
            offset_seconds REAL NOT NULL DEFAULT 0,
            rel_path TEXT NOT NULL,
            mime TEXT NOT NULL DEFAULT 'audio/webm',
            size_bytes INTEGER NOT NULL DEFAULT 0,
            transcribed INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_audio_chunks_pending
        ON audio_chunks(attendance_id, transcribed, source, offset_seconds);
        """
    )


def _migration_4_sgd_summary(conn: sqlite3.Connection) -> None:
    """Módulo, assunto e interpretação da dúvida gerados junto com o SGD."""
    for column in ("sgd_module", "sgd_subject", "sgd_question"):
        conn.execute(
            f"ALTER TABLE attendances ADD COLUMN {column} "
            "TEXT NOT NULL DEFAULT ''"
        )


def _migration_5_central_links(conn: sqlite3.Connection) -> None:
    """Links de artigos da Central informados pelo técnico no atendimento."""
    conn.execute(
        "ALTER TABLE attendances ADD COLUMN central_links "
        "TEXT NOT NULL DEFAULT '[]'"
    )


def _migration_6_user_admin(conn: sqlite3.Connection) -> None:
    """Nome, situação (ativo), último acesso e filas de atendimento dos usuários."""
    conn.execute(
        "ALTER TABLE users ADD COLUMN full_name TEXT NOT NULL DEFAULT ''"
    )
    conn.execute(
        "ALTER TABLE users ADD COLUMN active INTEGER NOT NULL DEFAULT 1"
    )
    conn.execute("ALTER TABLE users ADD COLUMN last_seen_at TEXT")
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS queues (
            id TEXT PRIMARY KEY,
            name TEXT UNIQUE NOT NULL COLLATE NOCASE,
            created_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS user_queues (
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            queue_id TEXT NOT NULL REFERENCES queues(id) ON DELETE CASCADE,
            PRIMARY KEY (user_id, queue_id)
        );
        """
    )


def _migration_7_profiles(conn: sqlite3.Connection) -> None:
    """Perfis de usuário personalizados; cada perfil tem um nível de acesso."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS profiles (
            id TEXT PRIMARY KEY,
            name TEXT UNIQUE NOT NULL COLLATE NOCASE,
            access TEXT NOT NULL CHECK (access IN ('admin', 'tecnico')),
            builtin INTEGER NOT NULL DEFAULT 0,
            created_at TEXT NOT NULL
        );
        """
    )
    now = utc_now()
    conn.executemany(
        "INSERT OR IGNORE INTO profiles(id, name, access, builtin, created_at) "
        "VALUES (?, ?, ?, 1, ?)",
        [
            ("tecnico", "Técnico", "tecnico", now),
            ("admin", "Administrador", "admin", now),
        ],
    )
    # users.role continua guardando o nível de acesso (admin/tecnico);
    # profile_id guarda o perfil escolhido, que pode ser personalizado.
    conn.execute("ALTER TABLE users ADD COLUMN profile_id TEXT")
    conn.execute("UPDATE users SET profile_id = role")


def _migration_8_central_live(conn: sqlite3.Connection) -> None:
    """Artigos da Central encontrados durante o atendimento (prévia sem IA)."""
    conn.execute(
        "ALTER TABLE attendances ADD COLUMN central_live_json "
        "TEXT NOT NULL DEFAULT '[]'"
    )


def _migration_9_knowledge_modules(conn: sqlite3.Connection) -> None:
    """Módulo da Central de cada artigo + progresso das importações de módulo."""
    conn.execute("ALTER TABLE knowledge_docs ADD COLUMN module TEXT")
    conn.execute("ALTER TABLE knowledge_docs ADD COLUMN module_id INTEGER")
    conn.execute("ALTER TABLE knowledge_docs ADD COLUMN code INTEGER")
    conn.executescript(
        """
        CREATE INDEX IF NOT EXISTS idx_knowledge_module
            ON knowledge_docs(module_id);

        CREATE TABLE IF NOT EXISTS central_module_imports (
            module_id INTEGER PRIMARY KEY,
            name TEXT NOT NULL,
            total INTEGER NOT NULL DEFAULT 0,
            imported INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL DEFAULT 'idle',
            error TEXT NOT NULL DEFAULT '',
            started_at TEXT,
            finished_at TEXT
        );
        """
    )

    for row in conn.execute("SELECT rowid, url FROM knowledge_docs").fetchall():
        found = re.search(r"[?&]codigo=(\d{1,7})\b", row[1] or "")

        if found:
            conn.execute(
                "UPDATE knowledge_docs SET code = ? WHERE rowid = ?",
                (int(found.group(1)), row[0]),
            )


def _migration_10_user_email(conn: sqlite3.Connection) -> None:
    """E-mail corporativo (login dos técnicos) e vínculo com a conta Google."""
    conn.execute("ALTER TABLE users ADD COLUMN email TEXT")
    conn.execute("ALTER TABLE users ADD COLUMN google_sub TEXT")
    conn.executescript(
        """
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_email
            ON users(email COLLATE NOCASE) WHERE email IS NOT NULL;
        CREATE UNIQUE INDEX IF NOT EXISTS idx_users_google_sub
            ON users(google_sub) WHERE google_sub IS NOT NULL;
        """
    )
    # Quem já usava um e-mail como nome de usuário passa a tê-lo como e-mail.
    rows = conn.execute(
        "SELECT id, username FROM users WHERE username LIKE '%_@_%._%' ORDER BY created_at"
    ).fetchall()
    taken: set[str] = set()

    for row in rows:
        email = row["username"].strip().lower()

        if " " in email or email in taken:
            continue

        taken.add(email)
        conn.execute("UPDATE users SET email = ? WHERE id = ?", (email, row["id"]))


def _migration_11_password_resets(conn: sqlite3.Connection) -> None:
    """Links de "Esqueci a senha" (só o hash do token é guardado)."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS password_resets (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT UNIQUE NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_password_resets_user
            ON password_resets(user_id);
        """
    )


def _migration_12_user_deleted(conn: sqlite3.Connection) -> None:
    """Usuário excluído: some da lista e não entra mais, mas os atendimentos
    dele continuam no histórico (com o nome que ele tinha)."""
    conn.execute("ALTER TABLE users ADD COLUMN deleted_at TEXT")


def _migration_13_email_verification(conn: sqlite3.Connection) -> None:
    """Cadastro pelo próprio colaborador só vale depois de confirmar o
    e-mail pelo link enviado. As contas que já existiam (criadas pelo
    administrador ou pelo Google) contam como confirmadas."""
    conn.executescript(
        """
        ALTER TABLE users ADD COLUMN email_verified INTEGER NOT NULL DEFAULT 1;

        CREATE TABLE IF NOT EXISTS email_verifications (
            id TEXT PRIMARY KEY,
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            token_hash TEXT UNIQUE NOT NULL,
            expires_at TEXT NOT NULL,
            used_at TEXT,
            created_at TEXT NOT NULL
        );

        CREATE INDEX IF NOT EXISTS idx_email_verifications_user
            ON email_verifications(user_id);
        """
    )


def _migration_14_login_known_ips(conn: sqlite3.Connection) -> None:
    """IPs (só o hash) de onde cada conta já entrou com sucesso. Com o login
    travado por excesso de erros, o dono ainda entra a partir deles."""
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS login_known_ips (
            user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
            ip_hash TEXT NOT NULL,
            last_success_at TEXT NOT NULL,
            PRIMARY KEY (user_id, ip_hash)
        );
        """
    )


def _migration_15_onboarding(conn: sqlite3.Connection) -> None:
    """Boas-vindas do primeiro acesso (como usar o site + escolher a fila).
    Quem já usava o site conta como já apresentado; só contas novas veem."""
    conn.executescript(
        """
        ALTER TABLE users ADD COLUMN onboarded_at TEXT;
        UPDATE users SET onboarded_at = created_at;
        """
    )


def _migration_16_queue_modules(conn: sqlite3.Connection) -> None:
    """Módulos de cada fila: na Base de Procedimentos, o atendimento vai para
    a fila do módulo dele (ex.: Utilitários → SUtecnica), e não para todas as
    filas de quem atendeu. Já vem com a divisão aprovada, se as filas existem."""
    from jdrel.services.modules import DEFAULT_QUEUE_MODULES

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS queue_modules (
            queue_id TEXT NOT NULL REFERENCES queues(id) ON DELETE CASCADE,
            module TEXT NOT NULL COLLATE NOCASE,
            PRIMARY KEY (queue_id, module)
        );

        CREATE INDEX IF NOT EXISTS idx_queue_modules_module
            ON queue_modules(module);
        """
    )
    for queue_name, modules in DEFAULT_QUEUE_MODULES.items():
        row = conn.execute(
            "SELECT id FROM queues WHERE name = ? COLLATE NOCASE", (queue_name,)
        ).fetchone()
        if row:
            conn.executemany(
                "INSERT OR IGNORE INTO queue_modules(queue_id, module) VALUES (?, ?)",
                [(row[0], module) for module in modules],
            )


MIGRATIONS = [
    _migration_1_transcript_segments,
    _migration_2_knowledge_fts,
    _migration_3_audio_chunks,
    _migration_4_sgd_summary,
    _migration_5_central_links,
    _migration_6_user_admin,
    _migration_7_profiles,
    _migration_8_central_live,
    _migration_9_knowledge_modules,
    _migration_10_user_email,
    _migration_11_password_resets,
    _migration_12_user_deleted,
    _migration_13_email_verification,
    _migration_14_login_known_ips,
    _migration_15_onboarding,
    _migration_16_queue_modules,
]


def run_migrations(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]

    for version, migration in enumerate(MIGRATIONS, start=1):
        if version > current:
            migration(conn)
            conn.execute(f"PRAGMA user_version = {version}")


def insert_segments(
    conn: sqlite3.Connection,
    attendance_id: str,
    segments: list[dict[str, Any]],
) -> None:
    conn.executemany(
        """
        INSERT INTO transcript_segments(
            attendance_id, source, start, "end", text
        )
        VALUES (?, ?, ?, ?, ?)
        """,
        [
            (
                attendance_id,
                str(seg.get("source", "")),
                float(seg.get("start") or 0),
                seg.get("end"),
                str(seg.get("text", "")),
            )
            for seg in segments
            if isinstance(seg, dict)
        ],
    )


def load_segments(attendance_id: str) -> list[dict[str, Any]]:
    with db() as conn:
        rows = conn.execute(
            """
            SELECT source, start, "end", text
            FROM transcript_segments
            WHERE attendance_id = ?
            ORDER BY start, source, id
            """,
            (attendance_id,),
        ).fetchall()

    return [dict(row) for row in rows]


def init_db() -> None:
    with db() as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT UNIQUE NOT NULL,
                password_hash TEXT NOT NULL,
                role TEXT NOT NULL DEFAULT 'tecnico',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS web_sessions (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
                token_hash TEXT UNIQUE NOT NULL,
                expires_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS attendances (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL REFERENCES users(id),
                started_at TEXT NOT NULL,
                ended_at TEXT,
                duration_seconds REAL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'em_andamento',
                transcript_json TEXT NOT NULL DEFAULT '[]',
                analysis_json TEXT NOT NULL DEFAULT '{}',
                central_json TEXT NOT NULL DEFAULT '[]',
                sgd_text TEXT NOT NULL DEFAULT '',
                notes TEXT NOT NULL DEFAULT '',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS knowledge_docs (
                id TEXT PRIMARY KEY,
                title TEXT NOT NULL,
                body TEXT NOT NULL,
                url TEXT NOT NULL DEFAULT '',
                source_name TEXT NOT NULL DEFAULT 'Importação local',
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS audit_log (
                id TEXT PRIMARY KEY,
                user_id TEXT,
                action TEXT NOT NULL,
                attendance_id TEXT,
                created_at TEXT NOT NULL,
                detail TEXT NOT NULL DEFAULT ''
            );

            CREATE TABLE IF NOT EXISTS sgd_versions (
                id TEXT PRIMARY KEY,
                attendance_id TEXT NOT NULL REFERENCES attendances(id) ON DELETE CASCADE,
                user_id TEXT NOT NULL REFERENCES users(id),
                content TEXT NOT NULL,
                label TEXT NOT NULL DEFAULT 'Edição',
                created_at TEXT NOT NULL
            );

            CREATE INDEX IF NOT EXISTS idx_attendance_user_date
            ON attendances(user_id, created_at DESC);

            CREATE INDEX IF NOT EXISTS idx_audit_attendance
            ON audit_log(attendance_id, created_at);
            """
        )

        run_migrations(conn)

        # Remove sessões vencidas.
        conn.execute(
            "DELETE FROM web_sessions WHERE expires_at < ?",
            (utc_now(),),
        )

        # Cadastros não confirmados há mais de 7 dias (lixo).
        purge_stale_registrations(conn)

        # Criação ou atualização do administrador definido no .env.
        username = os.getenv("ADMIN_USERNAME", "admin").strip() or "admin"
        password = env_admin_password()

        if password:
            existing = conn.execute(
                "SELECT id, password_hash FROM users WHERE username = ?",
                (username,),
            ).fetchone()

            if existing:
                # O administrador do .env sempre volta ativo: é o acesso de recuperação.
                conn.execute(
                    "UPDATE users SET role = 'admin', active = 1, "
                    "profile_id = CASE WHEN profile_id IN "
                    "(SELECT id FROM profiles WHERE access = 'admin') "
                    "THEN profile_id ELSE 'admin' END "
                    "WHERE username = ?",
                    (username,),
                )

                # Só troca a senha (e encerra as sessões) quando a do .env
                # mudou. Antes isso acontecia a cada início do servidor, e o
                # administrador era deslogado em todo reload e deploy.
                if not verify_password(password, existing["password_hash"]):
                    conn.execute(
                        "UPDATE users SET password_hash = ? WHERE id = ?",
                        (hash_password(password), existing["id"]),
                    )
                    conn.execute(
                        "DELETE FROM web_sessions WHERE user_id = ?",
                        (existing["id"],),
                    )
            else:
                conn.execute(
                    """
                    INSERT INTO users(
                        id, username, password_hash, role, profile_id, created_at,
                        onboarded_at
                    )
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(uuid.uuid4()),
                        username,
                        hash_password(password),
                        "admin",
                        "admin",
                        utc_now(),
                        # O administrador de recuperação não passa pelas boas-vindas.
                        utc_now(),
                    ),
                )


STALE_REGISTRATION_DAYS = 7


def purge_stale_registrations(conn: sqlite3.Connection) -> None:
    """Apaga cadastros que nunca confirmaram o e-mail há mais de 7 dias e
    nunca usaram o sistema (lixo de cadastros falsos ou esquecidos)."""
    cutoff = (datetime.now(timezone.utc) - timedelta(days=STALE_REGISTRATION_DAYS)).isoformat()
    conn.execute(
        """
        DELETE FROM users
        WHERE email_verified = 0 AND created_at < ?
          AND NOT EXISTS (SELECT 1 FROM attendances a WHERE a.user_id = users.id)
          AND NOT EXISTS (SELECT 1 FROM sgd_versions v WHERE v.user_id = users.id)
        """,
        (cutoff,),
    )


ADMIN_PASSWORD_MIN_PRODUCTION = 12

ADMIN_PASSPHRASE_MIN_PRODUCTION = 20


def admin_password_strong(password: str) -> bool:
    """Senha aceitável para o administrador em produção: 12+ caracteres com
    pelo menos 3 tipos (minúscula, maiúscula, número, símbolo), ou uma frase
    longa (20+). Recusa padrões como "palavra + ano", os primeiros que as
    listas de ataque testam."""
    kinds = sum(
        (
            any(c.islower() for c in password),
            any(c.isupper() for c in password),
            any(c.isdigit() for c in password),
            any(not c.isalnum() for c in password),
        )
    )
    return len(password) >= ADMIN_PASSPHRASE_MIN_PRODUCTION or (
        len(password) >= ADMIN_PASSWORD_MIN_PRODUCTION and kinds >= 3
    )


def env_admin_password() -> str:
    """ADMIN_PASSWORD do ambiente, se puder ser usada.

    Em produção, uma senha fraca é recusada: o usuário "admin" é previsível
    e é a conta mais poderosa do sistema. O administrador que já existe
    continua com a senha atual (nada é apagado) e o motivo vai para o log."""
    password = os.getenv("ADMIN_PASSWORD", "")
    production = os.getenv("APP_ENV", "development").lower() == "production"

    if password and production and not admin_password_strong(password):
        log.error(
            "ADMIN_PASSWORD ignorada: em produção ela precisa ter pelo menos %s "
            "caracteres com 3 tipos (minúscula, maiúscula, número, símbolo), ou "
            "%s caracteres. Defina uma senha forte nas variáveis do Railway.",
            ADMIN_PASSWORD_MIN_PRODUCTION,
            ADMIN_PASSPHRASE_MIN_PRODUCTION,
        )
        return ""

    return password


def write_audit(
    user_id: str | None,
    action: str,
    attendance_id: str | None = None,
    detail: str = "",
) -> None:
    with db() as conn:
        conn.execute(
            """
            INSERT INTO audit_log(
                id, user_id, action, attendance_id, created_at, detail
            )
            VALUES(?,?,?,?,?,?)
            """,
            (
                str(uuid.uuid4()),
                user_id,
                action,
                attendance_id,
                utc_now(),
                detail[:1000],
            ),
        )
