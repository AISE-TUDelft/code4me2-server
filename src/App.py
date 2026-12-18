"""
Application singleton class for Code4meV2.

This module contains the main App class that manages database connections,
Redis sessions, Celery broker, and completion models using the singleton pattern.
"""

import logging
import os
import threading
import time
from contextlib import contextmanager

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session, sessionmaker

from backend.celery_broker import CeleryBroker
from backend.redis_manager import RedisManager
from Code4meV2Config import Code4meV2Config


class App:
    """
    Singleton application class to manage database connections and application services.

    This class serves as the main application container that manages:
    - Database connection and session factory
    - Redis manager for session handling
    - Celery broker for background tasks
    - Completion models for AI functionality

    The class implements the singleton pattern to ensure only one instance exists
    throughout the application lifecycle.
    """

    __instance = None  # Class-level attribute to store the singleton instance

    def __new__(cls, *args, **kwargs):
        """
        Create or return the singleton instance.

        Implements the singleton pattern by ensuring only one instance
        of the App class can exist at any time.

        Returns:
            App: The singleton instance of the App class
        """
        if cls.__instance is None:
            cls.__instance = super(App, cls).__new__(cls)
        return cls.__instance

    def __init__(self):
        """
        Initialize the App instance.

        Sets up all private attributes and calls the setup method with default configuration.
        Uses a flag to ensure initialization only happens once for the singleton instance.
        """
        if not hasattr(self, "_initialized"):
            # Initialize all private attributes to None with type hints
            self.__engine = None
            self.__db_session_factory: sessionmaker = None  # type: ignore
            self.__config: Code4meV2Config = None  # type: ignore
            self.__redis_manager: RedisManager = None  # type: ignore
            self.__celery_broker: CeleryBroker = None  # type: ignore

            # Flag to ensure __init__ is only called once for singleton
            self._initialized: bool = True

            # Setup the application with default configuration
            self.__setup(Code4meV2Config())  # type: ignore

    def __setup(self, config: Code4meV2Config) -> None:
        """
        Sets up all application services and connections.

        This method initializes:
        1. Database engine and session factory
        2. Configuration storage
        3. Celery broker for background tasks
        4. Redis manager for session handling
        5. Completion models for AI functionality
        6. Background thread for session expiration monitoring
        7. Model preloading if configured

        Args:
            config (Code4meV2Config): Configuration object containing all settings

        Raises:
            RuntimeError: If database connection fails
        """
        # Build PostgreSQL database URL from configuration
        database_url = f"postgresql://{config.db_user}:{config.db_password}@{config.db_host}:{str(config.db_port)}/{config.db_name}"
        safe_db_label = f"{config.db_host}:{config.db_port}/{config.db_name}"

        # Create SQLAlchemy engine for database connections
        engine = create_engine(
            database_url,
            pool_size=config.db_pool_size,
            max_overflow=config.db_max_overflow,
            pool_timeout=config.db_pool_timeout,
            pool_recycle=config.db_pool_recycle,
            pool_pre_ping=True,
        )
        self.__engine = engine

        # Plain sessionmaker returns a fresh Session per call (safe for concurrent
        # FastAPI async coroutines and avoids leaked thread-local scoped_sessions).
        self.__db_session_factory = sessionmaker(
            autocommit=False, autoflush=False, bind=engine
        )

        # Test database connectivity by executing a simple query
        try:
            with engine.connect() as connection:
                connection.execute(text("SELECT 1"))  # Properly wrapped SQL statement
                logging.log(
                    logging.INFO, f"Connected to database {safe_db_label} successfully."
                )
        except Exception as e:
            logging.log(logging.ERROR, f"Failed to connect to the database: {e}")
            raise RuntimeError(
                f"Database {safe_db_label} is not accessible. Please check the configuration."
            )

        # Store configuration for later access
        self.__config = config

        # Initialize Redis manager for session and token management
        self.__redis_manager = RedisManager(
            host=config.redis_host,
            port=config.redis_port,
            auth_token_expires_in_seconds=config.auth_token_expires_in_seconds,
            session_token_expires_in_seconds=config.session_token_expires_in_seconds,
            email_verification_token_expires_in_seconds=config.email_verification_token_expires_in_seconds,
            reset_password_token_expires_in_seconds=config.reset_password_token_expires_in_seconds,
            token_hook_activation_in_seconds=config.token_hook_activation_in_seconds,
            password=config.redis_password,
        )

        # Skip broker + Redis expiration listener inside Celery worker processes.
        is_celery_worker = os.environ.get("CELERY_WORKER", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }

        if not is_celery_worker:
            # Initialize Celery broker for background task processing
            self.__celery_broker = CeleryBroker(
                host=config.celery_broker_host,
                port=config.celery_broker_port,
            )

            # Start background thread to listen for Redis key expiration events
            try:
                session_expiration_listener_thread = threading.Thread(
                    target=self.__redis_manager.listen_for_expired_keys,
                    args=(self.__db_session_factory,),
                    daemon=True,  # Thread will exit when main program exits
                )
                session_expiration_listener_thread.start()
            except Exception as e:
                logging.log(
                    logging.ERROR,
                    f"Exception happened in session expiration listener: {e}",
                )

    def get_db_session(self) -> Session:
        """
        WARNING: USE WITH CARE! MAKE SURE THE SESSION IS ROLLED BACK WHEN NEEDED AND CLOSED AFTER USE!
        Returns a new unmanaged database session.

        This method provides a fresh database session without automatic
        transaction management. The caller is responsible for committing,
        rolling back, and closing the session.

        Returns:
            Session: New SQLAlchemy database session

        Raises:
            RuntimeError: If database is not initialized

        Note:
            Caller must handle session lifecycle (commit/rollback/close)
            or use it within a 'with' statement for proper cleanup.
        """
        if self.__db_session_factory is None:
            raise RuntimeError("Database is not initialized. Call `App.setup` first.")
        return self.__db_session_factory()

    def get_config(self) -> Code4meV2Config:
        """
        Get the application configuration object.

        Returns:
            Code4meV2Config: The configuration object used to initialize the app
        """
        return self.__config

    def get_redis_manager(self) -> RedisManager:
        """
        Get the Redis manager instance.

        Returns:
            RedisManager: Redis manager for session and token operations
        """
        return self.__redis_manager

    def get_celery_broker(self) -> CeleryBroker:
        """
        Get the Celery broker instance.

        Returns:
            CeleryBroker: Celery broker for background task management
        """
        return self.__celery_broker

    @classmethod
    def get_instance(cls) -> "App":
        """
        Get the singleton instance of the App class.

        This class method provides access to the singleton instance,
        creating it if it doesn't exist yet.

        Returns:
            App: The singleton App instance
        """
        if cls.__instance is None:
            cls.__instance = cls()
        return cls.__instance

    def cleanup(self):
        """
        Clean up all application resources and connections.

        This method should be called when shutting down the application
        to ensure proper cleanup of:
        - Redis connections and sessions
        - Celery broker connections
        - Database session factory and connections

        Note:
            This method performs cleanup in the reverse order of initialization
            to ensure dependencies are properly handled.
        """
        # Only close: logins and sessions live in Redis and outlive this process.
        # Flushing them here signed every user out on each restart, and with
        # several workers sharing one Redis, whenever any one worker stopped.
        # Sessions still end, and persist, through their expiry hooks.
        self.__redis_manager.close()

        # Clean up Celery broker connections (absent in Celery worker processes)
        if self.__celery_broker is not None:
            self.__celery_broker.cleanup()

        # Close pooled database connections cleanly
        if self.__engine is not None:
            self.__engine.dispose()
