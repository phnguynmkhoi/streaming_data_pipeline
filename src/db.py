from sqlalchemy import create_engine, insert, update, delete
from sqlalchemy.orm import sessionmaker

from models import Base


def create_session(host, port, username, password, database):
    connection_string = f"postgresql://{username}:{password}@{host}:{port}/{database}"
    engine = create_engine(connection_string)

    Base.metadata.create_all(engine)

    Session = sessionmaker(bind=engine)
    session = Session()

    return session


DEFAULT_CHUNK_SIZE = 10_000


def bulk_insert(session, data_class, data, chunk_size=DEFAULT_CHUNK_SIZE):
    """Insert rows in chunks, committing each one.

    A single execute() over the whole list sends one statement and keeps the
    entire payload resident, which does not hold at the row counts the
    throughput runs use. Committing per chunk also breaks the WAL Debezium has
    to stream into bounded pieces instead of one multi-million-row transaction.
    """
    if not data:
        return
    for start in range(0, len(data), chunk_size):
        chunk = data[start:start + chunk_size]
        try:
            session.execute(insert(data_class), chunk)
            session.commit()
        except Exception as e:
            session.rollback()
            print(f"Error bulk inserting {data_class.__tablename__} "
                  f"rows {start}-{start + len(chunk)}:", e)


def update_row(session, data_class, pk_column, pk_value, values):
    try:
        stmt = update(data_class).where(getattr(data_class, pk_column) == pk_value).values(**values)
        session.execute(stmt)
        session.commit()
    except Exception as e:
        session.rollback()
        print(f"Error updating {data_class.__tablename__}:", e)


def delete_row(session, data_class, pk_column, pk_value):
    try:
        stmt = delete(data_class).where(getattr(data_class, pk_column) == pk_value)
        session.execute(stmt)
        session.commit()
    except Exception as e:
        session.rollback()
        print(f"Error deleting {data_class.__tablename__}:", e)
