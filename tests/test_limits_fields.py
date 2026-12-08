"""DateTimeField compares instants (aware values are stored in UTC); the ORM sorts IPAddressField numerically (`obele_ip`)."""

import datetime
import functools
import ipaddress
import sqlite3
import threading

import pytest
from obele import Database, DateTimeField, F, ForeignKeyField, IntegerField, IPAddressField, Max, Min, Model, TextField
from obele.orm import TimestampMixin

UTC = datetime.UTC
PLUS2 = datetime.timezone(datetime.timedelta(hours=2))
MINUS5 = datetime.timezone(datetime.timedelta(hours=-5))


def raw(sql, params=()):
	"""Return the rows of `sql` as plain tuples."""
	return [tuple(row) for row in Database.fetchall(sql, list(params))]


# ---------------------------------------------------------------- DateTimeField


class LimDtEvent(Model):
	table_name = "lim_dt_event"
	name = TextField()
	at = DateTimeField(nullable=True)


def make_events():
	"""Three instants written with offsets that reverse their text order."""
	LimDtEvent.create_table()
	# Instants: a=10:00Z, b=11:00Z, c=12:00Z.  As text with their offsets: c < b < a.
	a = LimDtEvent.create(name="a", at=datetime.datetime(2024, 5, 1, 15, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=5))))
	b = LimDtEvent.create(name="b", at=datetime.datetime(2024, 5, 1, 13, 0, tzinfo=PLUS2))
	c = LimDtEvent.create(name="c", at=datetime.datetime(2024, 5, 1, 7, 0, tzinfo=MINUS5))
	return a, b, c


def names(queryset):
	return [event.name for event in queryset.all()]


class TestDateTimeUtcStorage:
	def test_aware_values_are_stored_as_utc_text(self):
		make_events()
		assert raw("SELECT name, at FROM lim_dt_event ORDER BY id") == [
			("a", "2024-05-01T10:00:00+00:00"),
			("b", "2024-05-01T11:00:00+00:00"),
			("c", "2024-05-01T12:00:00+00:00"),
		]

	def test_values_read_back_are_aware_utc_for_the_same_instant(self):
		a, _, _ = make_events()
		loaded = LimDtEvent.get(id=a.id)
		assert loaded.at.tzinfo is UTC
		assert loaded.at == a.at
		assert loaded.at == datetime.datetime(2024, 5, 1, 10, 0, tzinfo=UTC)

	def test_naive_values_are_stored_and_read_back_unchanged(self):
		LimDtEvent.create_table()
		naive = datetime.datetime(2024, 5, 1, 15, 0, 0, 250000)
		event = LimDtEvent.create(name="n", at=naive)
		# Store an aware value in the same test: it must come back as UTC, the naive one untouched.
		LimDtEvent.create(name="p", at=naive.replace(tzinfo=PLUS2))
		assert raw("SELECT at FROM lim_dt_event ORDER BY id") == [("2024-05-01T15:00:00.250000",), ("2024-05-01T13:00:00.250000+00:00",)]
		loaded = LimDtEvent.get(id=event.id)
		assert loaded.at == naive
		assert loaded.at.tzinfo is None

	def test_order_by_follows_instants_across_offsets(self):
		make_events()
		assert names(LimDtEvent.order_by("at")) == ["a", "b", "c"]
		assert names(LimDtEvent.order_by("-at")) == ["c", "b", "a"]

	def test_order_with_and_without_microseconds(self):
		LimDtEvent.create_table()
		base = datetime.datetime(2024, 5, 1, 12, 0, 0, tzinfo=PLUS2)
		LimDtEvent.create(name="half", at=(base + datetime.timedelta(microseconds=500000)).astimezone(MINUS5))
		LimDtEvent.create(name="whole", at=base)
		LimDtEvent.create(name="next", at=base + datetime.timedelta(seconds=1))
		LimDtEvent.create(name="tiny", at=(base + datetime.timedelta(microseconds=1)).astimezone(UTC))
		# "+" sorts before ".", so a whole second sorts before the same second with a fraction.
		assert raw("SELECT name, at FROM lim_dt_event ORDER BY at") == [
			("whole", "2024-05-01T10:00:00+00:00"),
			("tiny", "2024-05-01T10:00:00.000001+00:00"),
			("half", "2024-05-01T10:00:00.500000+00:00"),
			("next", "2024-05-01T10:00:01+00:00"),
		]
		assert names(LimDtEvent.order_by("at")) == ["whole", "tiny", "half", "next"]
		assert names(LimDtEvent.filter(at__gt=base).order_by("-at")) == ["next", "half", "tiny"]

	def test_exact_filter_matches_the_instant_in_any_offset(self):
		make_events()
		instant = datetime.datetime(2024, 5, 1, 11, 0, tzinfo=UTC)
		assert names(LimDtEvent.filter(at=instant)) == ["b"]
		assert names(LimDtEvent.filter(at=instant.astimezone(MINUS5))) == ["b"]
		assert names(LimDtEvent.filter(at__in=[instant.astimezone(PLUS2)])) == ["b"]

	def test_aware_iso_string_filters_are_normalized(self):
		make_events()
		assert names(LimDtEvent.filter(at="2024-05-01T13:00:00+02:00")) == ["b"]
		assert names(LimDtEvent.filter(at__gte="2024-05-01T05:30:00-05:00").order_by("at")) == ["b", "c"]

	def test_comparison_and_range_filters_compare_instants(self):
		make_events()
		pivot = datetime.datetime(2024, 5, 1, 13, 30, tzinfo=PLUS2)  # 11:30Z
		assert names(LimDtEvent.filter(at__gt=pivot)) == ["c"]
		assert names(LimDtEvent.filter(at__lt=pivot).order_by("at")) == ["a", "b"]
		low = datetime.datetime(2024, 5, 1, 5, 30, tzinfo=MINUS5)  # 10:30Z
		high = datetime.datetime(2024, 5, 1, 21, 0, tzinfo=datetime.timezone(datetime.timedelta(hours=9)))  # 12:00Z
		assert names(LimDtEvent.filter(at__range=(low, high)).order_by("at")) == ["b", "c"]

	def test_latest_and_earliest_compare_instants(self):
		make_events()
		assert LimDtEvent.filter().latest("at").name == "c"
		assert LimDtEvent.filter().earliest("at").name == "a"

	def test_cursor_pagination_on_a_datetime_field(self):
		LimDtEvent.create_table()
		offsets = [PLUS2, MINUS5, UTC, datetime.timezone(datetime.timedelta(hours=9))]
		start = datetime.datetime(2024, 5, 1, 0, 0, tzinfo=UTC)
		for i in range(10):
			LimDtEvent.create(name=f"e{i}", at=(start + datetime.timedelta(hours=i)).astimezone(offsets[i % 4]))
		seen = []
		after = None
		while True:
			page = LimDtEvent.order_by("at").cursor_paginate(per_page=3, cursor_field="at", after=after)
			seen.extend(event.name for event in page.items)
			if not page.has_next:
				break
			after = page.end_cursor
			assert after.tzinfo is UTC
		assert seen == [f"e{i}" for i in range(10)]
		back = LimDtEvent.order_by("at").cursor_paginate(per_page=3, cursor_field="at", before=start + datetime.timedelta(hours=5))
		assert [event.name for event in back.items] == ["e2", "e3", "e4"]

	def test_rows_written_by_1x_with_other_offsets_load_and_bulk_update_normalizes_them(self):
		LimDtEvent.create_table()
		Database.execute(
			"INSERT INTO lim_dt_event (name, at) VALUES ('a', '2024-05-01T15:00:00+05:00'), ('b', '2024-05-01T13:00:00+02:00'), "
			"('c', '2024-05-01T07:00:00-05:00'), ('n', NULL)"
		)
		loaded = LimDtEvent.order_by("id").all()
		assert [event.at for event in loaded[:3]] == [datetime.datetime(2024, 5, 1, h, 0, tzinfo=UTC) for h in (10, 11, 12)]
		assert all(event.at.tzinfo is UTC for event in loaded[:3])
		# The documented way to normalize existing rows: load them and write them back.
		assert LimDtEvent.bulk_update(loaded, ["at"]) == 4
		assert raw("SELECT name, at FROM lim_dt_event ORDER BY id") == [
			("a", "2024-05-01T10:00:00+00:00"),
			("b", "2024-05-01T11:00:00+00:00"),
			("c", "2024-05-01T12:00:00+00:00"),
			("n", None),
		]
		assert names(LimDtEvent.filter(at__is_null=False).order_by("at")) == ["a", "b", "c"]

	def test_assignment_keeps_the_value_and_save_stores_utc(self):
		LimDtEvent.create_table()
		value = datetime.datetime(2024, 5, 1, 13, 0, tzinfo=PLUS2)
		event = LimDtEvent(name="x", at=value)
		assert event.at is value or event.at == value
		event.save()
		event.at = datetime.datetime(2024, 5, 1, 8, 0, tzinfo=MINUS5)
		event.save()
		assert raw("SELECT at FROM lim_dt_event") == [("2024-05-01T13:00:00+00:00",)]
		event.refresh()
		assert event.at.tzinfo is UTC

	def test_update_and_bulk_create_store_utc(self):
		LimDtEvent.create_table()
		LimDtEvent.bulk_create([{"name": "p", "at": datetime.datetime(2024, 1, 1, 1, 0, tzinfo=PLUS2)}])
		assert raw("SELECT at FROM lim_dt_event") == [("2023-12-31T23:00:00+00:00",)]
		LimDtEvent.filter(name="p").update(at=datetime.datetime(2024, 1, 1, 1, 0, tzinfo=MINUS5))
		assert raw("SELECT at FROM lim_dt_event") == [("2024-01-01T06:00:00+00:00",)]

	def test_instants_at_the_edge_of_the_range_are_kept_with_their_offset(self):
		LimDtEvent.create_table()
		edge = datetime.datetime(1, 1, 1, 1, 0, tzinfo=PLUS2)  # 23:00 on 0000-12-31 UTC: not representable
		top = datetime.datetime(9999, 12, 31, 23, 0, tzinfo=MINUS5)  # 04:00 on 10000-01-01 UTC: not representable
		normal = datetime.datetime(2024, 1, 1, 1, 0, tzinfo=PLUS2)
		for name, value in (("edge", edge), ("top", top), ("normal", normal)):
			LimDtEvent.create(name=name, at=value)
		assert raw("SELECT at FROM lim_dt_event ORDER BY id") == [
			("0001-01-01T01:00:00+02:00",),
			("9999-12-31T23:00:00-05:00",),
			("2023-12-31T23:00:00+00:00",),
		]
		assert [event.at for event in LimDtEvent.order_by("id").all()] == [edge, top, normal]

	def test_timestamp_mixin_filters_compare_instants(self):
		class LimDtStamped(TimestampMixin, Model):
			table_name = "lim_dt_stamped"
			name = TextField()

		LimDtStamped.create_table()
		row = LimDtStamped(name="s")
		row.save()
		stored = Database.fetch_value("SELECT created_at FROM lim_dt_stamped")
		assert stored.endswith("+00:00")
		created = LimDtStamped.get(id=row.id).created_at
		assert created.tzinfo is UTC
		# A bound expressed in another offset still compares by instant.
		just_before = (created - datetime.timedelta(seconds=1)).astimezone(MINUS5)
		just_after = (created + datetime.timedelta(seconds=1)).astimezone(datetime.timezone(datetime.timedelta(hours=9)))
		assert LimDtStamped.filter(created_at__gt=just_before).count() == 1
		assert LimDtStamped.filter(created_at__lt=just_after).count() == 1
		assert LimDtStamped.filter(updated_at=created.astimezone(PLUS2)).count() == 1


# ---------------------------------------------------------------- IPAddressField


IP_TEXTS = ["10.0.0.10", "fe80::1%eth1", "2001:db8::1", "10.0.0.2", "fe80::1", "192.168.0.1", "9.255.255.255", "::1", "fe80::1%eth0"]
IP_SORTED = ["9.255.255.255", "10.0.0.2", "10.0.0.10", "192.168.0.1", "::1", "2001:db8::1", "fe80::1", "fe80::1%eth0", "fe80::1%eth1"]


class LimIpHost(Model):
	table_name = "lim_ip_host"
	ip = IPAddressField(nullable=True)


def make_hosts():
	LimIpHost.create_table()
	for text in IP_TEXTS:
		LimIpHost.create(ip=text)


def ips(queryset):
	return [str(host.ip) for host in queryset.all()]


class TestIpOrdering:
	"""The ORM orders and order-compares IP addresses numerically; the column stays plain TEXT."""

	def test_column_is_plain_text(self):
		LimIpHost.create_table()
		sql = Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'lim_ip_host'")
		assert "ip TEXT" in sql and "COLLATE" not in sql

	def test_order_by_is_numeric_ipv4_before_ipv6_then_scope_and_text_is_unchanged(self):
		make_hosts()
		assert raw("SELECT ip FROM lim_ip_host ORDER BY id") == [(text,) for text in IP_TEXTS]
		assert ips(LimIpHost.order_by("ip")) == IP_SORTED
		assert ips(LimIpHost.order_by("-ip")) == IP_SORTED[::-1]
		assert str(LimIpHost.order_by("ip").first().ip) == IP_SORTED[0]
		assert str(LimIpHost.order_by("ip").last().ip) == IP_SORTED[-1]
		assert str(LimIpHost.latest("ip").ip) == IP_SORTED[-1]
		assert str(LimIpHost.earliest("ip").ip) == IP_SORTED[0]
		# Raw SQL sorts the text unless it asks for the collation, which every obele connection has.
		assert [row[0] for row in raw("SELECT ip FROM lim_ip_host ORDER BY ip")] == sorted(IP_TEXTS)
		assert [row[0] for row in raw("SELECT ip FROM lim_ip_host ORDER BY ip COLLATE obele_ip")] == IP_SORTED

	def test_invalid_text_sorts_after_every_address_by_text(self):
		make_hosts()
		Database.execute("INSERT INTO lim_ip_host (ip) VALUES ('zzz'), ('1.2.3'), (NULL)")
		texts = dict(raw("SELECT id, ip FROM lim_ip_host"))
		ordered = [texts[pk] for pk in LimIpHost.order_by("ip").values_list("id", flat=True).all()]
		assert ordered == [None, *IP_SORTED, "1.2.3", "zzz"]

	def test_comparisons_and_range_are_numeric(self):
		make_hosts()
		assert ips(LimIpHost.filter(ip__gt="10.0.0.2").order_by("ip")) == IP_SORTED[2:]
		assert ips(LimIpHost.filter(ip__gte="10.0.0.2").order_by("ip")) == IP_SORTED[1:]
		assert ips(LimIpHost.filter(ip__lt=ipaddress.ip_address("10.0.0.10")).order_by("ip")) == IP_SORTED[:2]
		assert ips(LimIpHost.filter(ip__lte="10.0.0.10").order_by("ip")) == IP_SORTED[:3]
		assert ips(LimIpHost.filter(ip__range=("10.0.0.0", "10.255.255.255")).order_by("ip")) == ["10.0.0.2", "10.0.0.10"]
		assert ips(LimIpHost.filter(ip__between=("10.0.0.3", "100.0.0.0")).order_by("ip")) == ["10.0.0.10"]
		assert ips(LimIpHost.exclude(ip__lt="::").order_by("ip")) == IP_SORTED[4:]

	def test_equality_in_and_other_fields_keep_plain_text_comparison(self):
		make_hosts()
		assert ips(LimIpHost.filter(ip="10.0.0.2")) == ["10.0.0.2"]
		assert ips(LimIpHost.filter(ip=ipaddress.ip_address("fe80::1"))) == ["fe80::1"]
		assert ips(LimIpHost.filter(ip__in=["::1", "10.0.0.10", "9.255.255.255"]).order_by("ip")) == ["9.255.255.255", "10.0.0.10", "::1"]
		# The ORM converts a filter value to the standard text first; stored text is compared as is,
		# so another spelling written by another tool is a different value, exactly as in 1.x.
		assert LimIpHost.filter(ip__in=["2001:DB8::1"]).count() == 1
		assert Database.fetch_value("SELECT COUNT(*) FROM lim_ip_host WHERE ip = '2001:DB8::1'") == 0
		for queryset in (
			LimIpHost.filter(ip="10.0.0.2"),
			LimIpHost.filter(ip__in=["::1"]),
			LimDtEvent.order_by("name").filter(name__gt="a"),
		):
			assert "COLLATE" not in queryset.as_sql()[0]

	def test_min_and_max_are_numeric(self):
		make_hosts()
		assert LimIpHost.filter().aggregate("MIN", "ip") == "9.255.255.255"
		assert LimIpHost.filter().aggregate("MAX", "ip") == "fe80::1%eth1"
		assert LimIpHost.filter(ip__lt="::").aggregate("MAX", "ip") == "192.168.0.1"
		sql = "SELECT MIN(ip COLLATE obele_ip), MAX(ip COLLATE obele_ip) FROM lim_ip_host WHERE ip COLLATE obele_ip < '::'"
		assert raw(sql) == [("9.255.255.255", "192.168.0.1")]

	def test_relations_f_expressions_and_annotations(self):
		class LimIpNet(Model):
			table_name = "lim_ip_net"
			name = TextField()

		class LimIpMember(Model):
			table_name = "lim_ip_member"
			net = ForeignKeyField(to=LimIpNet, related_name="members")
			ip = IPAddressField()
			gateway = IPAddressField()

		LimIpNet.create_table()
		LimIpMember.create_table()
		net = LimIpNet.create(name="n")
		for text in IP_TEXTS:
			LimIpMember.create(net=net, ip=text, gateway="10.0.0.9")
		above = LimIpMember.filter(ip__gt=F("gateway")).order_by("ip")
		assert [str(member.ip) for member in above.all()] == IP_SORTED[2:]
		# As text "10.0.0.10" < "9.0.0.0"; numerically no member is below it.
		assert LimIpNet.filter(members__ip__lt="9.0.0.0").count() == 0
		assert LimIpNet.filter(members__ip__lt="10.0.0.3").exists()
		row = LimIpNet.annotate(lo=Min("members__ip"), hi=Max("members__ip")).get(name="n")
		assert (row.lo, row.hi) == ("9.255.255.255", "fe80::1%eth1")

	def test_unique_and_primary_key_columns(self):
		class LimIpUnique(Model):
			table_name = "lim_ip_unique"
			ip = IPAddressField(unique=True)

		class LimIpKey(Model):
			table_name = "lim_ip_key"
			ip = IPAddressField(primary_key=True)
			label = TextField()

		LimIpUnique.create_table()
		LimIpKey.create_table()
		for text in IP_TEXTS:
			LimIpUnique.create(ip=text)
		with pytest.raises(Exception, match="UNIQUE"):
			LimIpUnique.create(ip="10.0.0.2")
		assert ips(LimIpUnique.order_by("ip")) == IP_SORTED
		created = LimIpKey.bulk_create([{"ip": text, "label": text} for text in IP_TEXTS])
		assert [str(item.ip) for item in created] == IP_TEXTS
		assert LimIpKey.get(ip="10.0.0.10").label == "10.0.0.10"
		assert ips(LimIpKey.order_by("ip")) == IP_SORTED
		assert ips(LimIpKey.filter(ip__gte="192.168.0.1", ip__lt="2001:db8::")) == ["192.168.0.1", "::1"]
		assert Database.integrity_check() == "ok"

	def test_foreign_key_to_an_ip_primary_key_orders_like_the_key(self):
		class LimIpNode(Model):
			table_name = "lim_ip_node"
			ip = IPAddressField(primary_key=True)

		class LimIpLink(Model):
			table_name = "lim_ip_link"
			node = ForeignKeyField(to=LimIpNode)
			n = IntegerField()

		LimIpNode.create_table()
		LimIpLink.create_table()
		assert "COLLATE" not in Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'lim_ip_link'")
		for i, text in enumerate(IP_TEXTS):
			LimIpLink.create(node=LimIpNode.create(ip=text), n=i)
		order = [IP_TEXTS.index(text) for text in IP_SORTED]
		assert [link.n for link in LimIpLink.order_by("node").all()] == order
		assert [link.n for link in LimIpLink.filter(node__gt="10.0.0.2").order_by("node").all()] == order[2:]

	def test_cursor_pagination_pages_in_numeric_order(self):
		class LimIpPaged(Model):
			table_name = "lim_ip_paged"
			ip = IPAddressField(unique=True)

		LimIpPaged.create_table()
		LimIpPaged.bulk_create([{"ip": text} for text in IP_TEXTS])
		seen = []
		page = LimIpPaged.order_by("ip").cursor_paginate(per_page=4, cursor_field="ip")
		while True:
			seen.extend(str(item.ip) for item in page.items)
			if not page.has_next:
				break
			page = LimIpPaged.order_by("ip").cursor_paginate(per_page=4, cursor_field="ip", after=page.end_cursor)
		assert seen == IP_SORTED

	def test_an_index_with_the_collation_serves_ordering_and_ranges(self):
		make_hosts()
		Database.execute("CREATE INDEX lim_ip_host_ord ON lim_ip_host (ip COLLATE obele_ip)")
		for queryset in (LimIpHost.order_by("ip").limit(3), LimIpHost.filter(ip__gt="10.0.0.2")):
			sql, params = queryset.as_sql()
			plan = " ".join(str(row[-1]) for row in Database.fetchall(f"EXPLAIN QUERY PLAN {sql}", params))
			assert "lim_ip_host_ord" in plan and "TEMP B-TREE" not in plan, plan
		assert ips(LimIpHost.filter(ip__gt="10.0.0.2").order_by("ip")) == IP_SORTED[2:]
		assert Database.integrity_check() == "ok"

	def test_existing_tables_need_no_migration(self):
		LimIpHost.create_table()  # what obele 1.x created: a plain TEXT column
		Database.executemany("INSERT INTO lim_ip_host (ip) VALUES (?)", [(text,) for text in IP_TEXTS])
		before = Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'lim_ip_host'")
		assert ips(LimIpHost.order_by("ip")) == IP_SORTED
		LimIpHost.migrate()
		assert Database.fetch_value("SELECT sql FROM sqlite_master WHERE name = 'lim_ip_host'") == before

	def test_other_tools_can_read_write_index_and_check_the_file(self, tmp_path):
		path = tmp_path / "plain.db"
		Database.configure(str(path))

		class LimIpTool(Model):
			table_name = "lim_ip_tool"
			ip = IPAddressField(unique=True)

		LimIpTool.create_table()
		LimIpTool.create(ip="10.0.0.2")
		Database.close_all()
		conn = sqlite3.connect(path)  # no obele_ip collation registered
		try:
			conn.execute("INSERT INTO lim_ip_tool (ip) VALUES ('9.0.0.1')")
			conn.execute("CREATE INDEX lim_ip_tool_extra ON lim_ip_tool (ip)")
			conn.commit()
			assert conn.execute("SELECT ip FROM lim_ip_tool ORDER BY ip").fetchall() == [("10.0.0.2",), ("9.0.0.1",)]
			assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
		finally:
			conn.close()
		assert [str(tool.ip) for tool in LimIpTool.order_by("ip").all()] == ["9.0.0.1", "10.0.0.2"]

	def test_collation_is_registered_on_worker_thread_and_transaction_connections(self):
		make_hosts()
		result = {}

		def worker():
			result["ips"] = [r[0] for r in raw("SELECT ip FROM lim_ip_host ORDER BY ip COLLATE obele_ip")]

		thread = threading.Thread(target=worker)
		thread.start()
		thread.join()
		assert result["ips"] == IP_SORTED
		with Database.transaction():
			LimIpHost.create(ip="10.0.0.3")
			assert ips(LimIpHost.order_by("ip"))[:4] == ["9.255.255.255", "10.0.0.2", "10.0.0.3", "10.0.0.10"]

	async def test_ordering_on_async_paths(self):
		make_hosts()
		assert [str(host.ip) for host in await LimIpHost.order_by("ip").aall()] == IP_SORTED
		async with Database.transaction():
			await LimIpHost.acreate(ip="10.0.0.3")
			below = await LimIpHost.filter(ip__lt="10.0.0.10").order_by("ip").aall()
			assert [str(host.ip) for host in below] == ["9.255.255.255", "10.0.0.2", "10.0.0.3"]

	def test_collation_function_orders_keys(self):
		from obele.orm.database import _collate_ip

		assert _collate_ip("10.0.0.2", "10.0.0.10") < 0
		assert _collate_ip("10.0.0.10", "10.0.0.2") > 0
		assert _collate_ip("::1", "::1") == 0
		assert _collate_ip("255.255.255.255", "::") < 0
		assert _collate_ip("fe80::1", "fe80::1%eth0") < 0
		assert _collate_ip("zzz", "fe80::1") > 0
		assert _collate_ip("abc", "abd") < 0
		assert _collate_ip("2001:DB8::1", "2001:db8::1") != 0
		keys = sorted(["b", "10.0.0.10", "a", "::2", "10.0.0.2"], key=functools.cmp_to_key(_collate_ip))
		assert keys == ["10.0.0.2", "10.0.0.10", "::2", "a", "b"]
