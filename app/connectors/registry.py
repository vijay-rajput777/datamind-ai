"""Maps a ConnectionType to its connector class. New database types register here only."""

from collections.abc import Callable

from app.connectors.base import DatabaseConnector
from app.connectors.mongodb.connector import MongoConnector
from app.connectors.mysql.connector import MySQLConnector
from app.connectors.postgres.connector import PostgresConnector
from app.connectors.types import ConnectionParams, ConnectionType
from app.core.config import Settings

ConnectorFactory = Callable[[ConnectionParams, Settings], DatabaseConnector]


class ConnectorRegistry:
    def __init__(self) -> None:
        self._factories: dict[ConnectionType, ConnectorFactory] = {
            ConnectionType.POSTGRESQL: PostgresConnector,
            ConnectionType.MYSQL: MySQLConnector,
            ConnectionType.MONGODB: MongoConnector,
        }

    def register(self, type_: ConnectionType, factory: ConnectorFactory) -> None:
        self._factories[type_] = factory

    def create(self, params: ConnectionParams, settings: Settings) -> DatabaseConnector:
        return self._factories[params.type](params, settings)
