from __future__ import annotations

import dataclasses
import inspect
import logging
from collections.abc import Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal, TypeVar

from pydantic import BaseModel

from drivine.backend.backends import backend_for
from drivine.backend.fragment_group import FragmentGroup
from drivine.backend.graph_statement import GraphStatement
from drivine.backend.matching_search import FullTextIndexLookup, MatchingSearch
from drivine.backend.nearest_search import NearestSearch, VectorIndexLookup
from drivine.backend.oracle import oracle_indexed_properties
from drivine.backend.oracle.oracle_fragments import calls_casing
from drivine.backend.page import Page
from drivine.backend.save_statement import SaveStatement
from drivine.backend.save_statement_builder import id_of, items, packed, props_of, root_of, stored, target
from drivine.backend.sql.node_ids import NO_NODE, lookup_id, read_back_key
from drivine.backend.vector_writes import split_vectors
from drivine.connection.database_type import DatabaseType
from drivine.connection.transaction_mode import TransactionMode
from drivine.cypher.shared_compiler import SearchIndex, VectorIndexFound
from drivine.drivine_error import DrivineError
from drivine.dsl.collection_sorts import sort_collections
from drivine.dsl.condition import Where
from drivine.dsl.index_advice_policy import IndexAdvicePolicy
from drivine.dsl.lower_copy_lookups import lowered, lowered_where
from drivine.dsl.model_scope import scope_of
from drivine.dsl.order_term import OrderTerm
from drivine.dsl.query import Query
from drivine.dsl.query_index_advisor import QueryIndexAdvisor
from drivine.dsl.rendered_query import RenderedQuery
from drivine.dsl.seek_value import SeekValue
from drivine.manager.cascade_type import CascadeType
from drivine.manager.contention import when_not_contended
from drivine.manager.edge_operations import EdgeOperations
from drivine.manager.group_operations import GroupOperations
from drivine.manager.non_atomic_batch_error import NonAtomicBatchError
from drivine.manager.null_policy import NullPolicy
from drivine.manager.patch_result import PatchResult
from drivine.manager.persistence_manager import PersistenceManager
from drivine.manager.removed_targets import RemovedTargets
from drivine.manager.save_options import SaveOptions
from drivine.manager.scored import Scored
from drivine.manager.stale_object_error import StaleObjectError
from drivine.mapper.graph_object_mapper import GraphObjectMapper
from drivine.model import stamps
from drivine.model.fragment_model import FragmentModel
from drivine.model.graph_view_model import GraphViewModel
from drivine.model.model_registry import ModelRegistry
from drivine.model.relationship_fragment_model import RelationshipFragmentModel
from drivine.model.relationship_model import RelationshipModel
from drivine.model.target_model import TargetModel
from drivine.model.vector_field import VectorField
from drivine.query.query_specification import QuerySpecification
from drivine.schema import node_id_index_check
from drivine.schema.constraint_manager import ConstraintManager
from drivine.schema.index_manager import IndexManager
from drivine.schema.lower_copy_catalog import LowerCopyCatalog
from drivine.schema.planned_managers import (
    SQL_STORES,
    PlannedConstraintManager,
    PlannedIndexManager,
    SchemaPlanning,
    SqlPlanHost,
)
from drivine.schema.schema_executor import SchemaExecutor
from drivine.schema.schema_grammar import SchemaGrammar, schema_grammar_for
from drivine.schema.schema_item import SchemaItem
from drivine.schema.schema_plan import SchemaPlan
from drivine.store.store_identity import StoreIdentity
from drivine.store.store_identity_resolver import StoreIdentityResolver
from drivine.transaction.transaction import current_transaction
from drivine.transaction.transactional import transaction

T = TypeVar("T")

logger = logging.getLogger("drivine.manager")
R = TypeVar("R")

UPDATE_ATTEMPTS = 3
"""How many times `update` loads, changes and saves before a node that keeps changing raises StaleObjectError."""

PATCH_ROWS = 1000
"""How many nodes a patch_all writes in one statement."""

BATCH_ROWS = 1000
"""How many fragments of a save_all go to one statement."""


class StatelessGraphObjectManager:
    """
    Loads and saves node fragments and views, one statement each. It remembers nothing between calls: what it does
    depends only on the object and the arguments, so nothing another writer does can make it write stale data.
    """

    def __init__(self, persistence_manager: PersistenceManager, registry: ModelRegistry | None = None) -> None:
        self.registry = registry or ModelRegistry()
        provider = getattr(persistence_manager, "provider", None)
        self.backend = backend_for(persistence_manager.type, getattr(provider, "graph_name", None))
        self.persistence_manager = persistence_manager
        """
        The manager's statements run through it. On a SQL store, the provider's first connection makes the graph's
        tables (see GraphTables), whichever manager asks first.
        """
        self.mapper = GraphObjectMapper(self.registry)
        self._warned_non_atomic = False
        self._identity: StoreIdentity | None = None
        self._lower_copy_catalog: LowerCopyCatalog | None = None
        """See `_lower_copies`."""
        self._casing_callable = False
        """Whether a session of this manager's was found to call the Oracle graph's casing functions: see `_casing`."""
        self.edges = EdgeOperations(self.registry, self._run_one, self._query, self.mapper, self.backend, self._used)
        """Relationships on their own, between stored nodes: see EdgeOperations."""
        self.groups = GroupOperations(
            self.registry, self._query, self.mapper, self.backend, self._group_lookups, self._used, self._casing
        )
        """Grouped reads: see GroupOperations."""
        self.index_advice = IndexAdvicePolicy.WARN
        """What an ordered query with no range index to seek into does: see IndexAdvicePolicy."""
        self.index_advisor = QueryIndexAdvisor(
            lambda: self.indexes, lambda: self.constraints, lambda: self._schema_grammar().ranges_per_property
        )
        """Checks ordered queries for a range index; `refresh` it after making indexes as the application runs."""

    @property
    def indexes(self) -> IndexManager:
        """
        Range, vector and full-text indexes of this manager's database: made idempotently, outside any transaction. On
        a SQL store, as the shared module plans them (see planned_managers).
        """
        planning = self.schema_planning()
        if planning is not None:
            return PlannedIndexManager(planning, self._schema_grammar(), database=self._registered_as())
        return IndexManager(
            self._schema_executor(),
            self._schema_grammar(),
            self.index_advisor.refresh,
            self._lower_copies(),
            database=self._registered_as(),
        )

    @property
    def constraints(self) -> ConstraintManager:
        """
        Uniqueness constraints of this manager's database: made idempotently, outside any transaction. On a SQL store,
        as the shared module plans them (see planned_managers).
        """
        planning = self.schema_planning()
        if planning is not None:
            return PlannedConstraintManager(planning, self._schema_grammar(), database=self._registered_as())
        return ConstraintManager(
            self._schema_executor(),
            self._schema_grammar(),
            self.index_advisor.refresh,
            self._lower_copies(),
            database=self._registered_as(),
        )

    def schema_planning(self) -> SchemaPlanning | None:
        """
        The shared module's schema plan of this manager's SQL store, with how its statements run here; None on a graph
        engine, whose schema drivine-python plans itself (liberation-data/drivine-python#515).
        """
        store = SQL_STORES.get(self.persistence_manager.type)
        if store is None:
            return None
        graph = getattr(self.backend, "graph", None)

        def changed() -> None:
            # The DSL's list of indexes, and on Oracle what a Cypher statement is compiled knowing, are read again.
            self.index_advisor.refresh()
            if graph is not None and store == "oracle":
                oracle_indexed_properties.changed(graph.name)

        host = SqlPlanHost(
            self._schema_executor(), self.persistence_manager, self._lower_copies(), changed, store == "oracle"
        )
        return SchemaPlanning(SchemaPlan(store, graph.name if graph is not None else None), self.database, host)

    async def store_identity(self) -> StoreIdentity:
        """
        The stable identity of the store this manager works on, minted in the store on first sight: equal for two
        managers when, and only when, they look at the same data. Resolved once for each manager.
        """
        if self._identity is None:
            self._identity = await StoreIdentityResolver(
                self.persistence_manager, self.backend, self.constraints
            ).resolve()
        return self._identity

    def _schema_executor(self) -> SchemaExecutor:
        provider = getattr(self.persistence_manager, "provider", None)
        if provider is None:
            raise DrivineError("Schema management needs a persistence manager that names its connection provider.")
        return SchemaExecutor(provider)

    def _registered_as(self) -> str:
        """
        The name this manager's database is registered under, which `database` is not where it was asked for as
        `default`: the first registered database's, by which SchemaManager lists it (drivine4j#886).
        """
        return getattr(getattr(self.persistence_manager, "provider", None), "name", None) or self.database

    def _model_of(self, type_: Any) -> TargetModel:
        """The model of a class an operation reads or writes, which is `_used` here."""
        model = self.registry.model_of(type_)
        self._used(model)
        return model

    def _used(self, model: TargetModel) -> None:
        """
        `model` is read or written through this manager: node_id_index_check checks the fragments it holds on this
        database, by its registered name (drivine4j#858). Never raises.
        """
        try:
            database = self._registered_as()
        except Exception:
            return
        node_id_index_check.used(database, model)

    def _schema_grammar(self) -> SchemaGrammar:
        return schema_grammar_for(self.persistence_manager.type, getattr(self.backend, "graph", None))

    @property
    def database(self) -> str:
        """Which database this manager works on."""
        return self.persistence_manager.database

    async def load_all(
        self,
        type_: type[T],
        where: str | Where | None = None,
        bindings: Mapping[str, Any] | None = None,
        *,
        order_by: OrderTerm | Sequence[OrderTerm] | None = None,
        limit: int | None = None,
        skip: int | None = None,
        seek: SeekValue | Sequence[SeekValue] | None = None,
        depth: Mapping[str, int] | None = None,
    ) -> list[T]:
        """
        Loads every object of the class, optionally filtered, ordered and paged:

            q = refs(PersonCareer)
            leads = await gom.load_all(
                PersonCareer, where=q.person.bio.contains("Lead"), order_by=q.person.name.asc(), limit=20
            )

        `where` is a condition, or a list of them all of which must hold, made from the class's references; or a
        Cypher predicate over the root, `n`, with its values in `bindings`. `seek` continues after a keyset cursor.
        `depth` overrides a recursive relationship's max_depth for this load, by field name.
        """
        target = self._model_of(type_)
        where = await self._lookups(where, target)
        query = Query(None, order_by, limit, skip, seek, depth)
        rendered = await self._rendered(target, where, bindings, query, await self._filter_indexes(where))
        if rendered.ordered:
            await self.index_advisor.check(
                self.index_advice,
                target.root if isinstance(target, GraphViewModel) else target,
                rendered.ordered,
                "seek" if rendered.seeks else "order_by",
                rendered.pinned,
            )
        page = Page(rendered.order_by, rendered.skip, rendered.limit)
        if isinstance(target, GraphViewModel):
            statement = await self._cased(
                lambda backend: backend.load_all_views(
                    target, rendered.where, rendered.depth, page, rendered.labels_tested
                )
            )
            rows = await self.persistence_manager.query(statement.spec(rendered.bindings))
            views = [self.mapper.view(target, row) for row in rows]
            sort_collections(views, rendered.collection_sorts)
            return views
        statement = self.backend.load_all_fragments(target, rendered.where, page, rendered.labels_tested)
        rows = await self.persistence_manager.query(statement.spec(rendered.bindings))
        return [self.mapper.fragment(target, row) for row in rows]

    async def load(self, type_: type[T], id: Any, *, depth: Mapping[str, int] | None = None) -> T | None:
        """The object whose root has the id, or None."""
        found = await self._load_row(type_, id, _checked(depth))
        return None if found is None else found[0]

    async def _load_row(self, type_: type[T], id: Any, depth: Mapping[str, int] | None = None) -> tuple[T, Any] | None:
        """The object whose root has the id, and the row it was mapped from; None when there is none."""
        target = self._model_of(type_)
        id = self._lookup_id(target, id)
        if id is NO_NODE:
            return None
        if isinstance(target, GraphViewModel):
            statement = await self._cased(lambda backend: backend.load_view(target, depth))
        else:
            statement = self.backend.load_fragment(target)
        rows = await self.persistence_manager.query(statement.spec({"id": id}))
        if len(rows) > 1:
            raise DrivineError(f"{len(rows)} {type_.__name__} roots have the id {id!r}. An id is one node's.")
        if not rows:
            return None
        if isinstance(target, GraphViewModel):
            return self.mapper.view(target, rows[0]), rows[0]
        return self.mapper.fragment(target, rows[0]), rows[0]

    async def count(
        self, type_: type[Any], where: str | Where | None = None, bindings: Mapping[str, Any] | None = None
    ) -> int:
        """How many objects of the class a load with the same filter would find."""
        target = self._model_of(type_)
        where = await self._lookups(where, target)
        rendered = await self._rendered(target, where, bindings, Query(), await self._filter_indexes(where))
        if isinstance(target, GraphViewModel):
            statement = await self._cased(
                lambda backend: backend.count_views(target, rendered.where, None, rendered.labels_tested)
            )
        else:
            statement = self.backend.count_fragments(target, rendered.where, rendered.labels_tested)
        return await self.persistence_manager.get_one(statement.spec(rendered.bindings))

    async def load_nearest(
        self,
        type_: type[T],
        vector: Sequence[float],
        *,
        top_k: int,
        search_k: int | None = None,
        threshold: float | None = None,
        where: str | Where | None = None,
        bindings: Mapping[str, Any] | None = None,
        property: str | None = None,
        partition_label: str | None = None,
        depth: Mapping[str, int] | None = None,
    ) -> list[Scored[T]]:
        """
        The nodes nearest `vector` by the fragment's VectorIndex field (a view's root's), as fragments or views, each
        with its score, nearest first:

            hits = await gom.load_nearest(Chunk, embedding, top_k=5, where=refs(Chunk).section_id.eq(section))

        A view's required relationships, `threshold` and `where` filter after the search, so a search can return fewer
        than `top_k`. `search_k` widens it: how many the index is asked for, at least `top_k`. On Lucene-backed engines
        the result queue is the search's beam, so a wider one finds true neighbours a narrow one misses, and a filter
        thins it less. `top_k` then trims after the filter.

        `property` names the VectorIndex field searched, needed only when the fragment declares more than one.
        `partition_label` searches the index of that label instead of the fragment's first: one vector index for each
        partition.
        """
        target = self._model_of(type_)
        predicate, values = await self._condition(target, where, bindings)
        root = target.root if isinstance(target, GraphViewModel) else target
        searched = _searched_vector(root, property)
        _check_top_k(top_k)
        if search_k is not None and (isinstance(search_k, bool) or not isinstance(search_k, int) or search_k < top_k):  # pyright: ignore[reportUnnecessaryIsInstance]
            raise DrivineError(
                f"search_k must be a whole number of at least top_k ({top_k}): a narrower search only loses hits."
            )
        label = partition_label or root.labels[0]
        nearest = NearestSearch(
            label,
            searched.property,
            searched.similarity,
            search_k if search_k is not None else top_k,
            predicate,
            threshold is not None,
            top_k if search_k is not None else None,
            _checked(depth) or {},
            await self._vector_table(label, searched.property, len(vector)),
            len(vector),
            partition_label,
            await self._vector_index(label, searched.property),
        )
        statement = await self._cased(lambda backend: backend.nearest(target, nearest))
        rows = await self.persistence_manager.query(
            statement.spec({**values, statement.vector_parameter: list(vector), "_threshold": threshold})
        )
        return [Scored(self._mapped(target, row["value"]), row["score"]) for row in rows]

    async def load_matching(
        self,
        type_: type[T],
        text: str,
        *,
        top_k: int,
        threshold: float | None = None,
        where: str | Where | None = None,
        bindings: Mapping[str, Any] | None = None,
        property: str | None = None,
        depth: Mapping[str, int] | None = None,
    ) -> list[Scored[T]]:
        """
        The nodes matching `text` by the fragment's FullTextIndex (a view's root's), as fragments or views, each with
        its relevance, scaled so that the best hit is 1, most relevant first. The text is the engine's full-text query
        language (Lucene on Neo4j), passed as it is: escape user input yourself. On FalkorDB it is read as Lucene's
        and rewritten in RediSearch's syntax, and a text with no word to look for, such as `-only`, is refused, as on
        the SQL stores.

        `top_k` is how many to return at most, after `threshold` and `where` filter. On Neo4j, Memgraph and FalkorDB it
        bounds the hits the index yields too, since every hit is held to scale the scores: `top_k` of them, or `top_k`
        times FILTERED_OVER_FETCH (10) when a `where`, a view's required relationship or path, or a label beyond the
        first (the index is over the first) filters them. A filter that passes fewer than one in that many of the best
        hits can then return fewer than `top_k` while the index holds more that pass it. The index is asked for no more
        than 2,147,483,647 hits, and Memgraph's for no more than 1,000,000.

        `property` names a property of the full-text index searched, needed only when the fragment declares more than
        one.

        The search is the shared module's on every store (drivine-cypher-compiler): on a graph engine, whose extra
        doesn't install it, it is installed on its own.
        """
        target = self._model_of(type_)
        predicate, values = await self._condition(target, where, bindings)
        root = target.root if isinstance(target, GraphViewModel) else target
        indexes = root.full_text_indexes
        if property is not None:
            stored = root.graph_properties.get(property, property)
            chosen = next((it for it in indexes if stored in it), None)
        else:
            chosen = indexes[0] if len(indexes) == 1 else None
        if chosen is None:
            raise DrivineError(
                f"{root.type.__name__} declares {len(indexes)} full-text indexes; name a property of the one to search."
                if indexes
                else f"{root.type.__name__} declares no FullTextIndex to search."
            )
        _check_top_k(top_k)
        matching = MatchingSearch(
            root.labels[0],
            chosen,
            top_k,
            predicate,
            threshold is not None,
            _checked(depth) or {},
            text=text,
            index=await self._full_text_index(root.labels[0], chosen),
        )
        statement = await self._cased(lambda backend: backend.matching(target, matching))
        rows = await self.persistence_manager.query(statement.spec({**values, "_threshold": threshold}))
        return [Scored(self._mapped(target, row["value"]), row["score"]) for row in rows]

    async def _vector_table(self, label: str, property: str, dimensions: int) -> str | None:
        """
        Where the store keeps a vector index as a table of its own (Oracle), or over its node table (Postgres), what
        the catalog says of it, for an index made for embeddings of `dimensions`, the size of the vector searched for;
        None elsewhere.
        """
        statement = getattr(self.backend, "vector_index_table", None)
        if statement is None:
            return None
        rows = await self.persistence_manager.query(statement(label, property, dimensions).spec())
        return rows[0] if rows else None

    async def _vector_index(self, label: str, property: str) -> VectorIndexFound | None:
        """
        On SQLite, what the catalog records of the vector index over the label's property: the size it was made for, and
        its side table of packed embeddings where it has one, which the search then reads. None elsewhere.
        """
        lookup = getattr(self.backend, "vector_index", None)
        if lookup is None:
            return None
        found: VectorIndexLookup = lookup(label, property)
        return found.found(await self.persistence_manager.query(found.statement.spec()))

    async def _full_text_index(self, label: str, properties: Sequence[str]) -> SearchIndex | None:
        """What the store's catalog records of the full-text index over the label's properties, where it keeps one."""
        lookup = getattr(self.backend, "full_text_index", None)
        if lookup is None:
            return None
        found: FullTextIndexLookup | None = lookup(label, properties)
        if found is None:
            return None
        return found.found(await self.persistence_manager.query(found.statement.spec()))

    def _mapped(self, target_: TargetModel, row: Any) -> Any:
        if isinstance(target_, GraphViewModel):
            return self.mapper.view(target_, row)
        return self.mapper.fragment(target_, row)

    async def save(
        self,
        obj: T,
        *,
        replace: Sequence[str] | Literal["all"] | None = None,
        removed_targets: RemovedTargets = RemovedTargets.KEEP,
        null_policy: NullPolicy = NullPolicy.IGNORE,
        only: Sequence[str] | None = None,
        except_: Sequence[str] | None = None,
        from_: T | None = None,
    ) -> T:
        """
        Writes the object in one statement: its fields that aren't None, and for a view, its relationships, each related
        node written whole. A save adds relationships and removes none, except from the fields named in `replace`,
        whose value is then the whole of the relationship. Returns the object, which carries the stamps the save left:
        use it from then on.

        An object whose root carries a stamp is checked: if the node changed since the object was loaded, nothing is
        written and StaleObjectError is raised. Outside a transaction, a save the engine turns away because another
        writer held what it writes is run again, after a pause. Inside one, it fails, and the transaction's owner
        decides.

        `from_` is the object as it was loaded, when `obj` is a changed copy of it. The save is then checked against the
        stamp `from_` carries, whatever stamp `obj` carries, which `obj` is given; and on an engine whose reads take no
        snapshot (Neo4j) also against each field of its root, as `update` checks its save: a load there can be handed
        another writer's stamp with the data from before its write, and a save checked by the stamp alone would write
        over that writer's change. A JsonPacked field is compared as a save packs it, so a node whose packed text
        another writer wrote with other spacing refuses the save. A copy may share an unchanged root with `from_`, as a
        view copied to change only a relationship does; change the root through a copy, not in place, or `from_` holds
        the change. A `from_` of another class, with another id, or with no stamp, and `obj` itself, which holds the
        changes rather than what was loaded, is refused with DrivineError before anything is written.
        """
        options = SaveOptions(replace, removed_targets, null_policy, only, except_)
        if from_ is not None:
            options = dataclasses.replace(options, loaded=self._loaded_as(obj, from_))
        saved = await self._write(obj, options, False)
        assert saved is not None
        return saved

    async def create(self, obj: T) -> T | None:
        """
        Makes the object's node only if no node has its id, in one statement, as `save` would make it. When one has,
        nothing is written and None is returned: it is then for `update` to merge into what is there. An object that
        carries a stamp was loaded, and is refused.
        """
        return await self._write(obj, SaveOptions(), True)

    async def update(
        self,
        type_: type[T],
        id: Any,
        change: Callable[[T], T | None | Awaitable[T | None]],
        attempts: int = UPDATE_ATTEMPTS,
    ) -> T | None:
        """
        Loads the object, applies `change`, and writes what the change altered: the root's fields that differ, a field
        set to None cleared, and for a view each relationship list that lost an item replaced (lists that only grew are
        added to). The save is checked against the stamp that was loaded; if the node changed meanwhile, it is loaded
        again and the change applied again, `attempts` times in all, then StaleObjectError is raised. Without a
        NodeStamp field a change by another writer isn't noticed. On Neo4j, whose reads take no snapshot, a load can be
        handed another writer's stamp with the data from before its write, so the save compares each field of the root
        as it was loaded too: each field's value, each property bag key by key, and the NodeLabels field.

        `change` may change the object it is given or return a copy (`model_copy`), but not give it another id or
        class, and may be async. Returns the saved object, or None when there is no such node or it is deleted
        meanwhile.
        """
        target_ = self._model_of(type_)
        id = self._lookup_id(target_, id)
        if id is NO_NODE:
            return None
        attempt = 0
        while True:
            attempt += 1
            found = await self._load_row(type_, id)
            if found is None:
                return None
            loaded, row = found
            before = _copy(loaded)
            result = change(loaded)
            if inspect.isawaitable(result):
                result = await result
            changed: T = loaded if result is None else result  # pyright: ignore[reportAssignmentType]
            # The root's properties as the load read them, which the save compares a packed field with.
            root_row: Mapping[str, Any] = (row.get("root") if isinstance(target_, GraphViewModel) else row) or {}
            loaded_properties: dict[str, Any] = dict(root_row.get("props") or {})
            options = dataclasses.replace(
                self._change_of(target_, before, changed), loaded_properties=loaded_properties
            )
            try:
                return await self._write(changed, options, False)
            except StaleObjectError as failure:
                if failure.id != id or attempt >= attempts:
                    raise
                if failure.deleted:
                    return None

    async def delete(
        self,
        type_: type[Any],
        id: Any,
        where: str | Where | None = None,
        bindings: Mapping[str, Any] | None = None,
        *,
        cascade: CascadeType = CascadeType.NONE,
    ) -> int:
        """
        Deletes the object whose root has the id, with the root's relationships. A view's root is deleted only if it
        meets the view's requirements, and `where`, a predicate over `n`, when given. A cascade deletes nodes the view
        reaches too, through the relationships a save of it writes: not those of its read-only fields. Returns the
        number of nodes deleted: the root and every node the cascade took, as drivine4j counts them (#375); without a
        cascade, 1, or 0 when there was none.

        A view that contains itself is deleted as it loads: every level of it, and what each level holds. A cascade
        that finds a node one level below such a relationship's max_depth is refused before anything is written,
        rather than leave that node and all it holds.

        Outside a transaction, a delete the engine turns away because another writer held what it deletes is run again,
        after a pause, as a save is.
        """
        target = self._model_of(type_)
        id = self._lookup_id(target, id)
        if id is NO_NODE:
            return 0
        predicate, values = await self._condition(target, where, bindings)
        statement = self.backend.delete(target, predicate, cascade)
        values = {**values, "id": id}
        if cascade in (CascadeType.DELETE_ALL, CascadeType.DELETE_ORPHAN):
            await self._refuse_cascade_below_depth(target, predicate, values)
        # FalkorDB gives DELETE_ORPHAN's sum as a float (#375).
        return int(await self._when_uncontended(lambda: self.persistence_manager.get_one(statement.spec(values))))

    def _lookup_id(self, target: TargetModel, given: Any) -> Any:
        """
        The id a lookup of the target's root by `given` binds: read as the NodeId field's type, on every store, and
        NO_NODE where no node can have it, for which no statement is run (see node_ids).
        """
        return lookup_id(root_of(target), given)

    async def _refuse_cascade_below_depth(
        self, target: TargetModel, where: str | None, values: Mapping[str, Any]
    ) -> None:
        """
        Refuses, before anything is written, a cascading delete that would stop short of the nodes a relationship to
        views of the same class reaches. The cascade follows such a relationship to its max_depth; a node one level
        further would have its relationship to a deleted node dropped and stay, with all it holds. The check is a read
        run before the delete: on FalkorDB, which has no transactions, nothing else could stop the delete midway.
        """
        for check in self.backend.cascade_depth_checks(target, where):
            beyond = int(await self.persistence_manager.get_one(check.statement.spec(values)))
            if beyond > 0:
                levels = "level" if check.max_depth == 1 else "levels"
                nodes = "node" if beyond == 1 else "nodes"
                raise DrivineError(
                    f"Cannot cascade-delete {target.type.__name__} '{values['id']}': {check.view}.{check.field} "
                    f"reaches {check.max_depth} {levels} deep (max_depth = {check.max_depth}), and {beyond} {nodes} "
                    f"below that would be left behind. Raise max_depth on {check.field} to cover the deepest level. "
                    "Nothing was deleted."
                )

    async def delete_all(
        self, type_: type[Any], where: str | Where | None = None, bindings: Mapping[str, Any] | None = None
    ) -> int:
        """
        Deletes every object a load with the same filter would find: its root, with the root's relationships. Without
        a filter, every one. Returns the number deleted. Outside a transaction, one the engine turns away because
        another writer held what it deletes is run again, after a pause, as a save is.
        """
        target = self._model_of(type_)
        where = await self._lookups(where, target)
        rendered = await self._rendered(target, where, bindings, Query(), await self._filter_indexes(where))
        statement = self.backend.delete_all(target, rendered.where, rendered.labels_tested)
        return await self._when_uncontended(lambda: self.persistence_manager.get_one(statement.spec(rendered.bindings)))

    async def save_all(
        self,
        objects: Sequence[T],
        *,
        replace: Sequence[str] | Literal["all"] | None = None,
        removed_targets: RemovedTargets = RemovedTargets.KEEP,
        null_policy: NullPolicy = NullPolicy.IGNORE,
        only: Sequence[str] | None = None,
        except_: Sequence[str] | None = None,
    ) -> list[T]:
        """
        Saves many objects, fragments and views of any classes, together. Fragments go in one statement for each 1,000,
        each merged on its id; a view is a statement of its own, as `save` writes it. Outside a transaction of the
        caller's, the statements run in one transaction, so a failure leaves nothing written; inside one, they join it.
        The fragments' classes go in the order of their names and the rows of each in the order of their ids, so that
        two batches over the same nodes take their locks in the same order.

        A fragment's stamp isn't checked: a batch only adds, and a fragment with a stale stamp is written all the same,
        keeping the stamp it had. A view that carries a stamp is checked as `save` checks it, and a stale one raises
        StaleObjectError, the batch then writing nothing. `replace` applies to views: a batch holding a fragment is
        refused with it. Returns the objects, in order.
        """
        options = SaveOptions(replace, removed_targets, null_policy, only, except_)
        fragments: dict[type, FragmentGroup] = {}
        views: list[T] = []
        for obj in objects:
            target_ = self._model_of(type(obj))
            # A view, or a fragment with a property bag or node labels, whose entries no row of a batch can carry, is a
            # statement of its own.
            if isinstance(target_, GraphViewModel) or target_.property_bags or target_.node_labels:
                views.append(obj)
                continue
            if replace:
                raise DrivineError(f"replace applies to views. The batch holds a {target_.type.__name__}.")
            fragments.setdefault(target_.type, FragmentGroup(target_)).objects.append(obj)
        entries: list[tuple[GraphStatement, list[FragmentGroup] | None, Any]] = []
        for chunk in _chunked(_lock_ordered(list(fragments.values())), BATCH_ROWS):
            entries.append((self.backend.fragment_batch(chunk, options), chunk, None))
        for view in views:
            statement = self.backend.save(self.registry.model_of(type(view)), view, options, False, self.registry)
            entries.append((statement, None, view))
        results = await self._run_batch([it[0] for it in entries])
        for (statement, groups, view), rows in zip(entries, results, strict=True):
            if groups is not None:
                self._hand_back_fragments(groups, rows[0])
            else:
                assert isinstance(statement, SaveStatement)
                self._hand_back(view, statement, rows[0])
        return list(objects)

    async def patch(
        self,
        type_: type[Any],
        id: Any,
        *,
        set: Mapping[str, Any] | None = None,
        clear: Sequence[str] = (),
        where: str | Where | None = None,
        bindings: Mapping[str, Any] | None = None,
    ) -> PatchResult:
        """
        Writes named fields of the node with the id, if it meets `where`, a predicate over `n`, in one statement,
        without loading it. `set` maps fields to values, and `clear` names fields to remove. It never makes a node,
        isn't checked against a stamp, and hands none back: a node it changed has a new stamp, so an object loaded
        before is refused when saved. On a view, the fields are its root's.
        """
        target = self._model_of(type_)
        root = root_of(target)
        named = [*(set or {}), *clear]
        self._assert_patchable(root, named)
        values: dict[str, Any] = {}
        for field in named:
            value = (set or {}).get(field)
            is_packed = value is not None and field in root.json_packed
            values[root.graph_properties.get(field, field)] = packed(value) if is_packed else stored(value)
        # After the fields are checked, so a patch no store takes is refused whatever its id finds.
        id = self._lookup_id(target, id)
        if id is NO_NODE:
            # A None id, or text that is no value of the id's type, finds no node (#528): nothing is run.
            return PatchResult(False, False, False)
        predicate, values_bound = await self._condition(target, await self._lookups(where, target), bindings)
        props, vectors = split_vectors(root, values)
        statement = self.backend.patch_one(root, predicate)
        spec = statement.spec({**values_bound, "id": id, "set": props, "vectors": vectors})
        row = await self._when_uncontended(lambda: self.persistence_manager.get_one(spec))
        return PatchResult(row["found"], row["applied"], row["changed"])

    async def patch_all(
        self,
        objects: Sequence[Any],
        *,
        only: Sequence[str] | None = None,
        except_: Sequence[str] | None = None,
        null_policy: NullPolicy = NullPolicy.IGNORE,
    ) -> list[PatchResult]:
        """
        Writes named fields of many nodes, each where its node is there, making none. One result for each object, in
        order. `only` or `except_` is required: to write every field, save. Under NullPolicy.IGNORE, the default, a
        named field that is None is left as the store has it. For a view the fields are its root's; its relationships
        aren't written. The nodes are written PATCH_ROWS to a statement, and the statements run as one batch, as
        `save_all` runs its: outside a transaction of the caller's, in one transaction, so a failure, or a value refused
        in any of them, leaves nothing written; inside one, they join it.
        """
        if not objects:
            return []
        if (only is None) == (except_ is None):
            raise DrivineError("patch_all needs only or except_, not both. To write every field of an object, save it.")
        kind: Any = objects[0].__class__
        if any(type(it) is not kind for it in objects):
            raise DrivineError(f"patch_all takes objects of one class; the first is a {kind.__name__}.")
        target_ = self._model_of(kind)
        root = root_of(target_)
        self._assert_patchable(root, list(only or []))
        written = [
            field
            for field in root.graph_properties
            if (field in only if only is not None else field not in (except_ or ()))
            and field not in (root.node_id_field, root.stamp_field)
        ]
        excluded = [it for it in root.graph_properties if it not in written]
        rows: list[dict[str, Any]] = []
        for obj in objects:
            fragment = getattr(obj, target_.root_field) if isinstance(target_, GraphViewModel) else obj
            props = props_of(root, fragment, excluded, null_policy is NullPolicy.CLEAR, only or ())
            props, vectors = split_vectors(root, props)
            rows.append({"id": id_of(root, fragment), "props": props, "vectors": vectors})
        ids = [it["id"] for it in rows]
        if len(set_of(ids)) != len(ids):
            raise DrivineError("patch_all takes each id once.")
        # In order of id, so that two calls over the same nodes take their locks in the same order.
        ordered = sorted(rows, key=lambda it: str(it["id"]))
        # Every chunk bound before any runs, so a value refused in any writes nothing; then run as one batch, which
        # rolls back on failure, as drivine4j's patchAll runs its chunks as one SaveExecutor batch (#512).
        statement = self.backend.patch_many(root)
        chunks: list[GraphStatement] = [
            _Bound(statement.text, statement.bindings, statement.spec({"rows": ordered[start : start + PATCH_ROWS]}))
            for start in range(0, len(ordered), PATCH_ROWS)
        ]
        results: dict[Any, PatchResult] = {}
        for rows in await self._run_batch(chunks):
            for it in rows:
                results[it["id"]] = PatchResult(it["found"], it["found"], it["changed"])
        return [results[_keyed(results, it)] for it in ids]

    async def _condition(
        self, target_: TargetModel, where: str | Where | None, bindings: Mapping[str, Any] | None
    ) -> tuple[str | None, dict[str, Any]]:
        """
        A filter as a predicate over `n`, with its values: as the caller wrote it, read as the store reads it (see the
        backend's `written`), or conditions written for the store, with the casing written out where they call the
        Oracle graph's functions of casing and the session may not (see `_casing`).
        """
        if where is None or isinstance(where, str):
            return self.backend.written(where, bindings) if where else where, dict(bindings or {})
        written, values = self.backend.render_where(where, target_, self._labels)
        if calls_casing(written):
            inline = await self._casing()
            if inline is not None:
                written, values = inline.render_where(where, target_, self._labels)
        return written, {**(bindings or {}), **values}

    async def _cased(self, build: Callable[[Any], GraphStatement]) -> GraphStatement:
        """
        The statement `build` writes with the backend, written again with the backend that writes the casing out where
        the fragments in it, a view's own among them (a path ordered by a hop's property), call the Oracle graph's
        functions of casing and the session may not call them (see `_casing`).
        """
        statement = build(self.backend)
        if statement.calls is not None and statement.calls.casing:
            inline = await self._casing()
            if inline is not None:
                return build(inline)
        return statement

    async def _casing(self) -> Any | None:
        """
        The backend that writes the query DSL's fragments with `toLower()` and `toUpper()` written out, where they call
        the Oracle graph's functions of casing and this manager's session may not call them; None where it may, or
        where the backend writes none. Such a statement is written so, as a Cypher statement is compiled again, rather
        than refused (drivine-cypher-spec#919). Asked on a schema connection of its own, of the same database and user
        as the manager's statements (see OracleConnection.calls_casing): a session found to call them is remembered.
        """
        without = getattr(self.backend, "without_casing", None)
        if without is None or self._casing_callable:
            return None
        try:
            executor = self._schema_executor()
        except DrivineError:
            # No connection of its own to ask on: written to call them, as drivine4j writes it.
            return None
        self._casing_callable = await executor.casing_stored()
        return None if self._casing_callable else without()

    async def _rendered(
        self,
        target_: TargetModel,
        where: str | Where | None,
        bindings: Mapping[str, Any] | None,
        query: Query,
        indexed: Sequence[SchemaItem] = (),
    ) -> RenderedQuery:
        """
        A load's query written for the store. A `where` the caller wrote is read as the store reads it (see the
        backend's `written`), and joined to what the query's terms write, such as a keyset. `indexed` is what
        conditions may be read through (see `_filter_indexes`). Its terms are written with the casing written out where
        they call the Oracle graph's functions of casing and the session may not (see `_casing`).
        """
        _checked(query.depth)
        conditions = None if where is None or isinstance(where, str) else where
        rendered = self.backend.render_query(
            dataclasses.replace(query, where=conditions), target_, self._labels, indexed
        )
        if calls_casing(rendered.where, rendered.order_by):
            # Written again with the casing written out where the session may not call its functions: see `_casing`.
            inline = await self._casing()
            if inline is not None:
                rendered = inline.render_query(
                    dataclasses.replace(query, where=conditions), target_, self._labels, indexed
                )
        if not isinstance(where, str):
            return dataclasses.replace(rendered, bindings={**(bindings or {}), **rendered.bindings})
        where = self.backend.written(where, bindings) if where else where
        predicate = f"({where}) AND {rendered.where}" if rendered.where else where
        return dataclasses.replace(rendered, where=predicate, bindings={**(bindings or {}), **rendered.bindings})

    def _lower_copies(self) -> LowerCopyCatalog | None:
        """
        The record of which lowercased copies every node of a label has, which an index or constraint that ignores case
        fills in, read and kept for this manager: none for a store with no schema connection.
        """
        if self._lower_copy_catalog is None:
            try:
                executor = self._schema_executor()
                grammar = self._schema_grammar()
            except DrivineError:
                return None
            self._lower_copy_catalog = LowerCopyCatalog(executor.run, grammar.lower_copies, self.store_identity)
        return self._lower_copy_catalog

    async def _lookups(self, where: str | Where | None, target_: TargetModel) -> str | Where | None:
        """
        The filter, its case-insensitive comparisons of the root's `CaseInsensitive` properties made comparisons with
        their lowercased copies, where every node is known to have them (see lower_copy_lookups); a filter written as
        Cypher or SQL as it is.
        """
        if where is None or isinstance(where, str):
            return where
        return lowered_where(where, target_, await self._filled_copies(root_of(target_)))

    async def _group_lookups(self, model: FragmentModel, where: Where) -> Where:
        """A grouped read's condition, over the lowercased copies where it can be: see `_lookups`."""
        return lowered(where, scope_of(model), await self._filled_copies(model))

    async def _filled_copies(self, root: FragmentModel) -> set[str]:
        """The `CaseInsensitive` properties of the fragment whose copy every node of a label of it is known to have."""
        catalog = self._lower_copies() if root.lower_copied else None
        return await catalog.filled(root.labels, root.lower_copied) if catalog is not None else set()

    async def _filter_indexes(self, where: str | Where | None) -> list[SchemaItem]:
        """
        The range indexes and uniqueness constraints conditions may be read through, where the store reads a filter
        through them (see SchemaGrammar's labelled_indexes): none for a Cypher filter, nor elsewhere.
        """
        if where is None or isinstance(where, str):
            return []
        try:
            if not self._schema_grammar().labelled_indexes:
                return []
        except DrivineError:
            return []
        return await self.index_advisor.indexed()

    def _labels(self, type_: type) -> list[str]:
        return self.registry.fragment(type_).labels

    # ----- Writing -----

    async def _run_batch(self, statements: list[GraphStatement]) -> list[list[Any]]:
        """
        Runs statements as one batch: joining the caller's transaction if there is one, otherwise in a transaction of
        its own, rolled back on failure and run again when the engine turns it away for contention. A checked save that
        finds its root stale (it returns no row) fails the batch.
        """
        if not statements:
            return []
        auto_commit = self._auto_commit_mode()
        if len(statements) > 1 and auto_commit is not None:
            if auto_commit is TransactionMode.STRICT:
                raise NonAtomicBatchError("FalkorDB", len(statements))
            if not self._warned_non_atomic:
                self._warned_non_atomic = True
                logger.warning(
                    "A batch of %s statements runs statement by statement on FalkorDB, which has no multi-statement "
                    "transactions: a failure part way leaves what ran before it.",
                    len(statements),
                )

        async def each() -> list[list[Any]]:
            results: list[list[Any]] = []
            for statement in statements:
                rows = await self.persistence_manager.query(statement.spec())
                if isinstance(statement, SaveStatement) and statement.expected_stamp is not None and not rows:
                    raise _StaleInBatch(statement)
                results.append(rows)
            return results

        async def in_transaction() -> list[list[Any]]:
            async with transaction():
                return await each()

        try:
            if current_transaction() is not None:
                return await each()
            if len(statements) == 1 or auto_commit is not None:
                return await when_not_contended(each, self.backend.contended)
            return await when_not_contended(in_transaction, self.backend.contended)
        except _StaleInBatch as stale:
            raise await self._stale_object(stale.statement) from None

    def _auto_commit_mode(self) -> TransactionMode | None:
        """The transaction mode of an engine that commits each statement as it runs; None for one that doesn't."""
        provider = getattr(self.persistence_manager, "provider", None)
        return (
            getattr(provider, "transaction_mode", None)
            if self.persistence_manager.type is DatabaseType.FALKORDB
            else None
        )

    def _hand_back_fragments(self, groups: list[FragmentGroup], result: Mapping[str, Any]) -> None:
        """Gives each fragment of a batch the stamp the batch left, as far as it was current."""
        for i, group in enumerate(groups):
            model = group.model
            if not model.stamp_field or not model.node_id_field:
                continue
            found = {it["id"]: it["stamp"] for it in result["groups"][i]["before"]}
            now = {it["id"]: it["stamp"] for it in result["groups"][i]["after"]}
            for obj in group.objects:
                node_id = _keyed(now, getattr(obj, model.node_id_field))
                carried = getattr(obj, model.stamp_field)
                setattr(obj, model.stamp_field, stamps.handed_back(carried, found.get(node_id, ""), now[node_id]))

    @staticmethod
    def _assert_patchable(root: FragmentModel, fields: list[str]) -> None:
        refused = [
            it
            for it in fields
            if it in (root.node_id_field, root.stamp_field)
            or it in root.transient_fields
            or any(bag.field == it for bag in root.property_bags)
            or (root.node_labels is not None and root.node_labels.field == it)
        ]
        if refused:
            raise DrivineError(f"A patch can't write {', '.join(refused)} of {root.type.__name__}.")
        unknown = [it for it in fields if it not in root.graph_properties]
        if unknown:
            raise DrivineError(f"{root.type.__name__} has no field {', '.join(unknown)} to patch.")
        if len(set_of(fields)) != len(fields):
            raise DrivineError("A patch names each field once.")

    async def _when_uncontended(self, statement: Callable[[], Awaitable[R]]) -> R:
        """Runs a write again when the engine turns it away for contention, unless inside a caller's transaction."""
        if current_transaction() is not None:
            return await statement()
        return await when_not_contended(statement, self.backend.contended)

    async def _run_one(self, statement: GraphStatement) -> Any:
        return await self._when_uncontended(lambda: self.persistence_manager.get_one(statement.spec()))

    async def _query(self, statement: GraphStatement) -> list[Any]:
        return await self.persistence_manager.query(statement.spec())

    async def _write(self, obj: T, given: SaveOptions, create_only: bool) -> T | None:
        target_ = self._model_of(type(obj))
        options = await self._with_held_keys(target_, obj, given)
        statement = self.backend.save(target_, obj, options, create_only, self.registry)

        async def run() -> list[Any]:
            return await self.persistence_manager.query(statement.spec())

        try:
            rows = (
                await run()
                if current_transaction() is not None
                else await when_not_contended(run, self.backend.contended)
            )
        except Exception as failure:
            # Turned away every time while another writer held the node: for a checked save, the answer is the same as
            # for a stale one. Nothing was written; load again and re-apply.
            if statement.expected_stamp is not None and self.backend.contended(failure):
                assert statement.root is not None
                raise StaleObjectError(
                    statement.root.type, statement.root_id, statement.expected_stamp, None, False
                ) from failure
            raise
        if not rows:
            if create_only:
                return None
            raise await self._stale_object(statement)
        self._hand_back(obj, statement, rows[0])
        return obj

    async def _with_held_keys(self, target_: TargetModel, obj: Any, options: SaveOptions) -> SaveOptions:
        """
        Under NullPolicy.CLEAR, a root with property bags or an open NodeLabels field is read first for the keys it
        holds, so that a save removes the entries a bag no longer has: one more statement, which writes nothing.
        """
        if options.null_policy is not NullPolicy.CLEAR:
            return options
        root = root_of(target_)
        root_object = getattr(obj, target_.root_field, None) if isinstance(target_, GraphViewModel) else obj
        reads = root.property_bags or (root.node_labels is not None and root.node_labels.members is None)
        root_id = getattr(root_object, root.node_id_field, None) if root.node_id_field else None
        if not reads or root_id is None:
            return options
        held = await self.persistence_manager.query(self.backend.held_properties(root).spec({"id": root_id}))
        return dataclasses.replace(options, held_properties=held[0] if held else {})

    def _change_of(self, target_: TargetModel, before: Any, changed: Any) -> SaveOptions:
        """
        What a change altered, as save options. The stamp the object was loaded with is put back, so the save is checked
        against it whatever the change did with the object's.
        """
        if type(changed) is not type(before):
            raise DrivineError(
                f"An update of a {type(before).__name__} must leave it one, not a {type(changed).__name__}."
            )
        root = root_of(target_)
        if isinstance(target_, GraphViewModel):
            root_before, root_after = getattr(before, target_.root_field), getattr(changed, target_.root_field)
        else:
            root_before, root_after = before, changed
        assert root.node_id_field is not None
        if getattr(root_after, root.node_id_field, None) != getattr(root_before, root.node_id_field):
            raise DrivineError(
                f"An update of {root.type.__name__} {getattr(root_before, root.node_id_field)!r} can't give it "
                f"another id."
            )
        if root.stamp_field:
            setattr(root_after, root.stamp_field, getattr(root_before, root.stamp_field))
        ignored = {root.node_id_field, root.stamp_field, *root.transient_fields}
        fields = [
            *root.graph_properties,
            *(it.field for it in root.property_bags),
            *([root.node_labels.field] if root.node_labels else []),
        ]
        only = [it for it in fields if it not in ignored and getattr(root_before, it) != getattr(root_after, it)]
        replace: list[str] = []
        if isinstance(target_, GraphViewModel):
            for rel in target_.relationships:
                after = set(_related_ids(rel, getattr(changed, rel.field, None)))
                if any(it not in after for it in _related_ids(rel, getattr(before, rel.field, None))):
                    replace.append(rel.field)
        # The root as loaded, before the change ran: the save compares the node with it where a read takes no snapshot.
        return SaveOptions(replace=replace or None, null_policy=NullPolicy.CLEAR, only=only, loaded=root_before)

    def _loaded_as(self, obj: Any, from_: Any) -> Any:
        """
        Readies `obj` to be saved as a changed copy of `from_`, the object as it was loaded: its root is given the stamp
        `from_` carries, as `update` puts back the stamp it loaded. Returns `from_`'s root, which the save compares the
        node with where a read takes no snapshot.
        """
        if type(from_) is not type(obj):
            raise DrivineError(
                f"from_ is a {type(from_).__name__}, and the object saved a {type(obj).__name__}. Give the object as "
                f"it was loaded."
            )
        if from_ is obj:
            raise DrivineError(_SAVED_ITSELF)
        target_ = self._model_of(type(obj))
        root = root_of(target_)
        if isinstance(target_, GraphViewModel):
            saved_root, loaded_root = getattr(obj, target_.root_field, None), getattr(from_, target_.root_field, None)
        else:
            saved_root, loaded_root = obj, from_
        if saved_root is None:
            raise DrivineError(f"The {type(obj).__name__} saved has no root fragment.")
        if loaded_root is None:
            raise DrivineError(f"The {type(from_).__name__} given as from_ has no root fragment.")
        if root.node_id_field is None:
            raise DrivineError(
                f"{root.type.__name__} has no NodeId field, so it can't be saved: a save merges on the id."
            )
        id_, loaded_id = getattr(saved_root, root.node_id_field, None), getattr(loaded_root, root.node_id_field, None)
        if loaded_id != id_:
            raise DrivineError(
                f"from_ is the {type(from_).__name__} {loaded_id!r}, and the object saved {id_!r}. Give the object as "
                f"it was loaded."
            )
        if root.stamp_field is None:
            raise DrivineError(
                f"{root.type.__name__} has no NodeStamp field, so a save of a {type(obj).__name__} has no stamp to be "
                f"checked against what was loaded. Give it one, or save without from_."
            )
        loaded_stamp = getattr(loaded_root, root.stamp_field, None)
        if loaded_stamp is None:
            raise DrivineError(
                f"The {type(from_).__name__} given as from_ carries no stamp, so nothing says what it was loaded with. "
                f"Give it as it was loaded, with its NodeStamp field."
            )
        setattr(saved_root, root.stamp_field, loaded_stamp)
        return loaded_root

    def _hand_back(self, obj: Any, statement: SaveStatement, result: Mapping[str, Any]) -> None:
        """
        Gives the object (its root, and its stamped related nodes) the stamps a save left, as far as each was current.
        """
        for index, model in enumerate(statement.stamped_models):
            stamped = result["related"][index]
            found = {it["id"]: it["stamp"] for it in stamped["before"]}
            now = {it["id"]: it["stamp"] for it in stamped["after"]}
            assert model.node_id_field is not None and model.stamp_field is not None
            for node in _nodes_of(obj, model):
                node_id = _keyed(now, getattr(node, model.node_id_field))
                if node_id in now:
                    carried = getattr(node, model.stamp_field)
                    setattr(node, model.stamp_field, stamps.handed_back(carried, found.get(node_id, ""), now[node_id]))
        root = statement.root
        if root is not None and root.stamp_field:
            handed = stamps.handed_back(statement.expected_stamp, result.get("found") or "", result["now"])
            setattr(statement.root_object, root.stamp_field, handed)

    async def _stale_object(self, statement: SaveStatement) -> StaleObjectError:
        assert statement.root is not None and statement.expected_stamp is not None
        found = await self.persistence_manager.query(
            self.backend.found_stamp(statement.root).spec({"id": statement.root_id})
        )
        return StaleObjectError(
            statement.root.type, statement.root_id, statement.expected_stamp, found[0] if found else None, not found
        )


_SAVED_ITSELF = (
    "from_ is the object saved itself, so it holds the changes, not what was loaded. Save a copy changed from it "
    "(model_copy) and give from_ unchanged."
)


def _searched_vector(root: FragmentModel, property: str | None) -> VectorField:
    """The VectorIndex field a nearest search uses."""
    fields = root.vector_fields
    if property is not None:
        chosen = fields.get(property)
    else:
        chosen = next(iter(fields.values())) if len(fields) == 1 else None
    if chosen is None:
        raise DrivineError(
            f"{root.type.__name__} declares {len(fields)} VectorIndex fields; name the one to search with property."
            if fields and property is None
            else f"{root.type.__name__} declares no VectorIndex field{f' {property}' if property else ''} to search."
        )
    return chosen


def _check_top_k(top_k: int) -> None:
    if isinstance(top_k, bool) or not isinstance(top_k, int) or top_k < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
        raise DrivineError("top_k must be a whole number of at least 1.")


def _checked(depth: Mapping[str, int] | None) -> Mapping[str, int] | None:
    for field, it in (depth or {}).items():
        if isinstance(it, bool) or not isinstance(it, int) or it < 1:  # pyright: ignore[reportUnnecessaryIsInstance]
            raise DrivineError(f"The depth of {field} must be a whole number of at least 1.")
    return depth


def _keyed(by_id: Mapping[Any, Any], id: Any) -> Any:
    """
    The key `by_id`, results keyed by the id of each node, has for the node whose id an object holds as `id`: `id`
    itself where the store's results give the id as it was given (Postgres, SQLite, Neo4j, Memgraph), so two ids that
    read back alike (a Decimal and the float nearest it, a date and its text) stay apart, and otherwise `id` as the
    store reads it back (see read_back_key): Oracle reads it from the node, FalkorDB gives a date as its text, and each
    graph engine a UUID, which it is sent as (#583).
    """
    return id if id in by_id else read_back_key(id)


def _copy(obj: Any) -> Any:
    return obj.model_copy(deep=True) if isinstance(obj, BaseModel) else obj


def _related_ids(rel: RelationshipModel, value: Any) -> list[Any]:
    """The ids of the nodes a relationship field's value leads to."""
    related = rel.related
    into = target(rel)
    root = root_of(into)
    ids: list[Any] = []
    for item in items(rel, value):
        node = getattr(item, related.target_field, None) if isinstance(related, RelationshipFragmentModel) else item
        fragment = getattr(node, into.root_field, None) if isinstance(into, GraphViewModel) else node
        ids.append(getattr(fragment, root.node_id_field, None) if root.node_id_field else None)
    return ids


def _nodes_of(obj: Any, model: FragmentModel, seen: set[int] | None = None) -> list[Any]:
    """The instances of a fragment class the object holds, at any depth, the root included."""
    seen = set() if seen is None else seen
    if not isinstance(obj, BaseModel) or id(obj) in seen:
        return []
    seen.add(id(obj))
    if isinstance(obj, model.type):
        return [obj]
    found: list[Any] = []
    for name in type(obj).model_fields:
        value = getattr(obj, name, None)
        if isinstance(value, (list, tuple, set, frozenset)):
            for it in value:  # pyright: ignore[reportUnknownVariableType]
                found.extend(_nodes_of(it, model, seen))
        else:
            found.extend(_nodes_of(value, model, seen))
    return found


set_of = set
"""The builtin, under a name `patch`'s `set` argument doesn't hide."""


class _StaleInBatch(Exception):
    def __init__(self, statement: SaveStatement) -> None:
        super().__init__()
        self.statement = statement


def _lock_ordered(groups: list[FragmentGroup]) -> list[FragmentGroup]:
    """
    The groups of a batch in the order of their classes' names, and the objects of each in the order of their ids, so
    that two batches over the same nodes take their locks in the same order whatever order they were given in. Objects
    of one id keep the order they were given in.
    """
    return [
        FragmentGroup(group.model, sorted(group.objects, key=lambda it, model=group.model: str(id_of(model, it))))
        for group in sorted(groups, key=lambda it: it.model.type.__name__)
    ]


def _chunked(groups: list[FragmentGroup], size: int) -> list[list[FragmentGroup]]:
    """The groups in chunks of at most `size` rows, a group split across chunks where it is longer."""
    chunks: list[list[FragmentGroup]] = []
    current: list[FragmentGroup] = []
    rows = 0
    for group in groups:
        for start in range(0, len(group.objects), size):
            objects = group.objects[start : start + size]
            if rows + len(objects) > size and current:
                chunks.append(current)
                current, rows = [], 0
            current.append(FragmentGroup(group.model, objects))
            rows += len(objects)
    if current:
        chunks.append(current)
    return chunks


@dataclass(frozen=True)
class _Bound(GraphStatement):
    """A statement bound already, whose specification is the one it was bound as: one of patch_all's chunks."""

    bound: QuerySpecification[Any] | None = None

    def spec(self, more: Mapping[str, Any] | None = None) -> QuerySpecification[Any]:
        assert self.bound is not None and not more
        return self.bound
