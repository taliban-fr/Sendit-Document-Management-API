from sqlmodel import SQLModel, Session, create_engine
from dotenv import load_dotenv
import os

# Load environment variables
load_dotenv()

DATABASE_URL = os.getenv("DATABASE_URL")

engine = create_engine(
    DATABASE_URL,
    echo=True
)


def create_db_and_tables():
    from models.user import User  # noqa: F401
    from models.document import Document  # noqa: F401
    from models.webhook import Webhook  # noqa: F401  

    SQLModel.metadata.create_all(engine)


def get_session():
    with Session(engine) as session:
        yield session