import argparse
import asyncio
import hashlib
import os
import secrets
import sys
from datetime import datetime
from pathlib import Path

from dotenv import load_dotenv
from motor.motor_asyncio import AsyncIOMotorClient

from seed_postgres_scores import parse_students


ROOT = Path(__file__).resolve().parents[1]

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")
if hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8")


def hash_password(password: str, salt: str | None = None) -> tuple[str, str]:
    if salt is None:
        salt = secrets.token_hex(32)
    password_hash = hashlib.sha256(f"{password}{salt}".encode()).hexdigest()
    return password_hash, salt


def mongo_settings() -> tuple[str, str]:
    load_dotenv(ROOT / ".env")
    return (
        os.getenv("MONGODB_URL", "mongodb://localhost:27017"),
        os.getenv("MONGODB_DB_NAME", "utc-chatbot"),
    )


async def seed_student_accounts(
    students_path: Path,
    default_password: str,
    reset_passwords: bool,
    dry_run: bool,
) -> None:
    students = parse_students(students_path)
    mongo_url, mongo_db_name = mongo_settings()

    print(f"Students: {len(students)}")
    print(f"MongoDB: {mongo_db_name} ({mongo_url})")
    print(f"Default password: {default_password}")

    if dry_run:
        print("Dry run: chưa cập nhật MongoDB.")
        return

    client = AsyncIOMotorClient(mongo_url)
    db = client[mongo_db_name]

    created = 0
    updated = 0
    skipped_admin = 0
    now = datetime.utcnow()

    try:
        await db.users.create_index("username", unique=True)
        await db.users.create_index("student_code", unique=True, sparse=True)

        for student in students:
            student_code = student["student_code"]
            existing = await db.users.find_one({"username": student_code})

            if existing and existing.get("role") != "user":
                skipped_admin += 1
                continue

            update_data = {
                "username": student_code,
                "role": "user",
                "student_code": student_code,
                "student_name": student["student_name"],
                "student_class": student["student_class"],
                "email": existing.get("email") if existing else None,
                "is_active": True,
                "updated_at": now,
            }

            if not existing or reset_passwords:
                password_hash, salt = hash_password(default_password)
                update_data["password_hash"] = password_hash
                update_data["salt"] = salt

            update_data = {key: value for key, value in update_data.items() if value is not None}

            result = await db.users.update_one(
                {"username": student_code},
                {
                    "$set": update_data,
                    "$setOnInsert": {"created_at": now},
                },
                upsert=True,
            )

            if result.upserted_id:
                created += 1
            else:
                updated += 1

        print(f"Created: {created}")
        print(f"Updated: {updated}")
        print(f"Skipped non-student accounts: {skipped_admin}")
        print("Đã seed tài khoản sinh viên thành công.")
    finally:
        client.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Seed MongoDB accounts for students.")
    parser.add_argument("--students", default=str(ROOT / "sv.txt"))
    parser.add_argument("--password", default="123456")
    parser.add_argument("--reset-passwords", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    args = parser.parse_args()

    asyncio.run(
        seed_student_accounts(
            students_path=Path(args.students),
            default_password=args.password,
            reset_passwords=args.reset_passwords,
            dry_run=args.dry_run,
        )
    )


if __name__ == "__main__":
    main()
