from __future__ import annotations

from typing import TYPE_CHECKING, Any

from drivine.fail_code import Failure, carried, failure_of

if TYPE_CHECKING:
    from drivine.query.query_specification import QuerySpecification


class DrivineError(Exception):
    """
    The base of Drivine's errors. One raised for a failed statement holds the statement's specification, and the
    database's error as its `__cause__`.

    Where the statement failed as Neo4j fails it, it says so alike on every store, Neo4j's and the SQL stores
    (liberation-data/drivine-cypher-spec#1019): `gql_status`, Neo4j's GQLSTATE (`22012`), `gql_causes`, the GQLSTATE of
    each cause beneath it (`("22N28",)`), and `neo4j_code`, Neo4j's error code
    (`Neo.ClientError.Statement.ArithmeticError`). On Neo4j they are its driver's, and on Memgraph, which shares it,
    the driver's general `50N42` with Memgraph's own code; on a SQL store they are the code a compiled statement's
    failure carries, or that the store's own error maps to (see drivine.fail_code). Where the store can't hold a value
    Neo4j gives, or the compiler can't work it out on it yet, `gql_status` is `DRIVINE_NOT_HELD`, Drivine's own, and
    `neo4j_code` is None: it is no Neo4j error. For any other error each is None, or empty.
    `failure` holds the three, and the compiler's message where the failure carried its code, so an error made of this
    one keeps them (see drivine.fail_code.Failure); None where there are none.
    """

    def __init__(
        self, message: str | None = None, spec: QuerySpecification[Any] | None = None, failure: Failure | None = None
    ) -> None:
        super().__init__(message)
        self.spec = spec
        self.failure = failure

    @classmethod
    def with_root_cause(cls, cause: BaseException, spec: QuerySpecification[Any] | None = None) -> DrivineError:
        """The error of a statement that failed with `cause`, with the failure it says (see drivine.fail_code)."""
        failure = failure_of(cause)
        message = None if failure is None else failure.message
        error = cls(message or str(cause) or type(cause).__name__, spec, failure)
        error.__cause__ = cause
        return error

    @classmethod
    def failing(cls, text: str | None) -> DrivineError:
        """
        The error a compiled statement's failure raises on SQLite, `text` being its `drivine_fail` argument or its write
        program's `raise` message: the message after the code it carries, with the code's GQLSTATE, causes and Neo4j
        error code; or the text as it is, where it carries none.
        """
        found = None if text is None else carried(text, context=False)
        if found is None:
            return cls(text)
        return cls(found.message, failure=Failure(found.gql_status, found.gql_causes, found.neo4j, found.message))

    @property
    def root_cause(self) -> BaseException | None:
        return self.__cause__

    @property
    def gql_status(self) -> str | None:
        """Neo4j's GQLSTATE for the failure, as Neo4j gives it for the same statement over the same row."""
        return None if self.failure is None else self.failure.gql_status

    @property
    def gql_causes(self) -> tuple[str, ...]:
        """The GQLSTATE of each cause beneath the failure, outermost first: empty where Neo4j gives it none."""
        return () if self.failure is None else self.failure.gql_causes

    @property
    def neo4j_code(self) -> str | None:
        """Neo4j's error code for the failure (`Neo.ClientError.Statement.TypeError`); None for DRIVINE_NOT_HELD."""
        return None if self.failure is None else self.failure.neo4j_code
