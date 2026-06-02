import argparse
import asyncio
import csv
import os
import random
import re
import sys
from io import StringIO
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import asyncpg
from dotenv import load_dotenv


ROOT = Path(__file__).resolve().parents[1]

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def read_text(path: Path) -> str:
    data = path.read_bytes()
    if not data:
        return ""
    for encoding in ("utf-8-sig", "utf-8", "cp1258"):
        try:
            return data.decode(encoding)
        except UnicodeDecodeError:
            continue
    return data.decode("latin-1")


def parse_students(path: Path) -> list[dict]:
    text = read_text(path)
    students = []

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.lower().startswith(("sinh viên", "stt")):
            continue

        parts = [part.strip() for part in re.split(r"\t+", line) if part.strip()]
        if len(parts) < 4 or not parts[0].isdigit() or not parts[1].isdigit():
            continue

        students.append(
            {
                "student_code": parts[1],
                "student_name": " ".join(parts[2:]),
                "student_class": "CNTT2",
            }
        )

    if not students:
        raise ValueError(f"Không đọc được sinh viên nào từ {path}")

    return students


def parse_subjects(path: Path) -> list[dict]:
    text = read_text(path)
    if not text.strip():
        raise ValueError(f"{path} đang rỗng, chưa thể thay dữ liệu bảng subjects")

    subjects = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue

        lower = line.lower()
        if lower.startswith(("stt", "subject_id", "mã", "ma ", "id")):
            continue

        if "\t" in line:
            parts = [part.strip() for part in line.split("\t")]
        else:
            parts = next(csv.reader(StringIO(line)))
            parts = [part.strip() for part in parts]

        if len(parts) < 4:
            continue

        # Export hocphan.txt:
        # STT | Mã lớp học phần | Tên lớp học phần | Số tín | ... | Học kỳ, đợt | ...
        if parts[0].isdigit() and len(parts) >= 9 and parts[3].isdigit():
            subject_id = int(parts[0])
            subject_name = parts[2]
            credits = int(parts[3])
            semester = normalize_semester(parts[8])
        elif parts[0].isdigit() and not parts[1].isdigit() and parts[-1].isdigit():
            subject_id = int(parts[0])
            subject_name = " ".join(parts[1:-1])
            credits = int(parts[-1])
            semester = None
        elif len(parts) >= 4 and parts[0].isdigit() and parts[1].isdigit() and parts[-1].isdigit():
            subject_id = int(parts[1])
            subject_name = " ".join(parts[2:-1])
            credits = int(parts[-1])
            semester = None
        else:
            continue

        subjects.append(
            {
                "subject_id": subject_id,
                "subject_name": subject_name,
                "subject_credits": credits,
                "semester": semester,
            }
        )

    if not subjects:
        raise ValueError(
            f"Không đọc được học phần nào từ {path}. File cần có dạng: subject_id<TAB>subject_name<TAB>số tín"
        )

    return subjects


def normalize_semester(raw_value: str) -> str | None:
    match = re.search(r"(\d{4})_(\d{4})_([1-4])", raw_value or "")
    if not match:
        return None

    start_year, end_year, semester = match.groups()
    return f"ki{semester}-{start_year}-{end_year}"


def letter_grade(score: float) -> str:
    if score >= 9.0:
        return "A+"
    if score >= 8.5:
        return "A"
    if score >= 8.0:
        return "B+"
    if score >= 7.0:
        return "B"
    if score >= 6.5:
        return "C+"
    if score >= 5.5:
        return "C"
    if score >= 5.0:
        return "D+"
    if score >= 4.0:
        return "D"
    return "F"


def normalize_dsn() -> str:
    load_dotenv(ROOT / ".env")

    dsn = os.getenv("POSTGRES_URI") or os.getenv("DATABASE_URL")
    if dsn:
        if dsn.startswith("postgresql+asyncpg://"):
            dsn = "postgresql://" + dsn.split("://", 1)[1]

        parsed = urlsplit(dsn)
        if parsed.password and "@" in parsed.password:
            user = quote(parsed.username or "", safe="")
            password = quote(parsed.password, safe="")
            host = parsed.hostname or "localhost"
            port = f":{parsed.port}" if parsed.port else ""
            netloc = f"{user}:{password}@{host}{port}"
            dsn = urlunsplit((parsed.scheme, netloc, parsed.path, parsed.query, parsed.fragment))
        return dsn

    user = os.getenv("DB_USER", "postgres")
    password = quote(os.getenv("DB_PASSWORD", ""), safe="")
    host = os.getenv("DB_HOST", "localhost")
    port = os.getenv("DB_PORT", "5432")
    db_name = os.getenv("DB_NAME", "lma_chatbot")
    return f"postgresql://{user}:{password}@{host}:{port}/{db_name}"


def quote_identifier(value: str) -> str:
    return '"' + value.replace('"', '""') + '"'


def maintenance_dsn(dsn: str, database: str = "postgres") -> tuple[str, str]:
    parsed = urlsplit(dsn)
    db_name = parsed.path.lstrip("/")
    maintenance = urlunsplit((parsed.scheme, parsed.netloc, f"/{database}", parsed.query, parsed.fragment))
    return maintenance, db_name


async def ensure_database(dsn: str) -> None:
    maintenance, db_name = maintenance_dsn(dsn)
    if not db_name:
        raise RuntimeError("DSN không có tên database")

    try:
        conn = await asyncpg.connect(dsn=dsn)
    except asyncpg.InvalidCatalogNameError:
        admin_conn = await asyncpg.connect(dsn=maintenance)
        try:
            exists = await admin_conn.fetchval("select 1 from pg_database where datname = $1", db_name)
            if not exists:
                await admin_conn.execute(f"create database {quote_identifier(db_name)}")
                print(f"Created database: {db_name}")
        finally:
            await admin_conn.close()
    else:
        await conn.close()


def make_scores(students: list[dict], subjects: list[dict], seed: int) -> list[dict]:
    rng = random.Random(seed)
    fallback_semesters = ("ki1-2024-2025", "ki2-2024-2025")
    rows = []

    for student in students:
        for index, subject in enumerate(subjects):
            first = round(rng.uniform(5.0, 9.8), 1)
            second = round(rng.uniform(5.0, 9.8), 1)
            final = round(rng.uniform(4.0, 10.0), 1)
            total = round(first * 0.2 + second * 0.2 + final * 0.6, 1)
            rows.append(
                {
                    "score_text": letter_grade(total),
                    "score_first": first,
                    "score_second": second,
                    "score_final": final,
                    "score_over_rall": total,
                    "semester": subject.get("semester") or fallback_semesters[index % len(fallback_semesters)],
                    "student_code": student["student_code"],
                    "subject_id": subject["subject_id"],
                }
            )

    return rows


async def ensure_tables(conn: asyncpg.Connection) -> None:
    await conn.execute(
        """
        create table if not exists students (
            student_code varchar(20) primary key,
            student_name varchar(100) not null,
            student_class varchar(20)
        )
        """
    )
    await conn.execute(
        """
        create table if not exists subjects (
            subject_id integer primary key,
            subject_name varchar(255) not null,
            subject_credits integer
        )
        """
    )
    await conn.execute(
        """
        create table if not exists scores (
            id serial primary key,
            score_text varchar(10),
            score_first real,
            score_second real,
            score_final real,
            score_over_rall real,
            semester varchar(30),
            student_code varchar(20) not null references students(student_code) on delete cascade,
            subject_id integer not null references subjects(subject_id) on delete cascade
        )
        """
    )


async def seed(students_path: Path, subjects_path: Path, dry_run: bool, seed_value: int) -> None:
    students = parse_students(students_path)
    subjects = parse_subjects(subjects_path)
    scores = make_scores(students, subjects, seed_value)

    print(f"Students: {len(students)}")
    print(f"Subjects: {len(subjects)}")
    print(f"Scores: {len(scores)}")

    if dry_run:
        print("Dry run: chưa cập nhật database.")
        return

    dsn = normalize_dsn()
    await ensure_database(dsn)
    conn = await asyncpg.connect(dsn=dsn)
    try:
        await ensure_tables(conn)
        async with conn.transaction():
            await conn.execute("delete from scores")
            await conn.execute("delete from subjects")
            await conn.execute("delete from students")

            await conn.executemany(
                """
                insert into students (student_code, student_name, student_class)
                values ($1, $2, $3)
                """,
                [(row["student_code"], row["student_name"], row["student_class"]) for row in students],
            )

            await conn.executemany(
                """
                insert into subjects (subject_id, subject_name, subject_credits)
                values ($1, $2, $3)
                """,
                [(row["subject_id"], row["subject_name"], row["subject_credits"]) for row in subjects],
            )

            await conn.executemany(
                """
                insert into scores (
                    score_text, score_first, score_second, score_final,
                    score_over_rall, semester, student_code, subject_id
                )
                values ($1, $2, $3, $4, $5, $6, $7, $8)
                """,
                [
                    (
                        row["score_text"],
                        row["score_first"],
                        row["score_second"],
                        row["score_final"],
                        row["score_over_rall"],
                        row["semester"],
                        row["student_code"],
                        row["subject_id"],
                    )
                    for row in scores
                ],
            )

        print("Đã cập nhật PostgreSQL thành công.")
    finally:
        await conn.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed students, subjects and scores into PostgreSQL.")
    parser.add_argument("--students", default=str(ROOT / "sv.txt"))
    parser.add_argument("--subjects", default=str(ROOT / "hocphan.txt"))
    parser.add_argument("--seed", type=int, default=20260526)
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    asyncio.run(seed(Path(args.students), Path(args.subjects), args.dry_run, args.seed))


if __name__ == "__main__":
    main()
