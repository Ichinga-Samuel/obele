"""Tests for the model registry and string foreign-key resolution."""

import pytest
from obele import FieldValidationError, ForeignKeyField, Model, TextField
from obele.orm.model import _lookup_model, _model_key, _model_registry


def _make_model(name: str, module: str, table: str, **extra: object) -> type[Model]:
	"""Build a model class named `name` that reports `module` as its module."""
	namespace: dict[str, object] = {"__module__": module, "table_name": table, "label": TextField(nullable=True)}
	namespace.update(extra)
	return type(Model)(name, (Model,), namespace)


@pytest.fixture
def registry_sandbox():
	"""Yield a factory whose models are removed from the global registry afterwards."""
	created: list[type[Model]] = []

	def factory(name: str, module: str, table: str, **extra: object) -> type[Model]:
		"""Create a model and remember it for cleanup."""
		model = _make_model(name, module, table, **extra)
		created.append(model)
		return model

	yield factory
	for model in created:
		_model_registry.pop(_model_key(model), None)


class TestRegistryKeys:
	def test_same_name_in_different_modules_both_survive(self, registry_sandbox):
		first = registry_sandbox("Dup", "pkg.alpha", "dup_alpha")
		second = registry_sandbox("Dup", "pkg.beta", "dup_beta")

		assert first is not second
		assert _model_registry["pkg.alpha:Dup"] is first
		assert _model_registry["pkg.beta:Dup"] is second

	def test_redefining_in_the_same_module_replaces(self, registry_sandbox):
		registry_sandbox("Redef", "pkg.alpha", "redef_one")
		second = registry_sandbox("Redef", "pkg.alpha", "redef_two")

		assert _model_registry["pkg.alpha:Redef"] is second


class TestLookupModel:
	def test_bare_name_resolves_when_unique(self, registry_sandbox):
		model = registry_sandbox("Solo", "pkg.alpha", "solo_tbl")
		assert _lookup_model("Solo") is model

	def test_bare_name_is_ambiguous_across_modules(self, registry_sandbox):
		registry_sandbox("Ambi", "pkg.alpha", "ambi_alpha")
		registry_sandbox("Ambi", "pkg.beta", "ambi_beta")

		with pytest.raises(FieldValidationError, match="ambiguous") as exc:
			_lookup_model("Ambi")
		message = str(exc.value)
		assert "pkg.alpha:Ambi" in message and "pkg.beta:Ambi" in message

	def test_colon_qualified_reference_disambiguates(self, registry_sandbox):
		alpha = registry_sandbox("Qual", "pkg.alpha", "qual_alpha")
		beta = registry_sandbox("Qual", "pkg.beta", "qual_beta")

		assert _lookup_model("pkg.alpha:Qual") is alpha
		assert _lookup_model("pkg.beta:Qual") is beta

	def test_dotted_qualified_reference_disambiguates(self, registry_sandbox):
		alpha = registry_sandbox("Dotted", "pkg.alpha", "dotted_alpha")
		beta = registry_sandbox("Dotted", "pkg.beta", "dotted_beta")

		assert _lookup_model("pkg.alpha.Dotted") is alpha
		assert _lookup_model("pkg.beta.Dotted") is beta

	def test_unknown_reference_raises(self):
		with pytest.raises(FieldValidationError, match="not found in registry"):
			_lookup_model("NoSuchModelAnywhere")

	def test_unknown_qualified_reference_raises(self, registry_sandbox):
		registry_sandbox("Known", "pkg.alpha", "known_tbl")
		with pytest.raises(FieldValidationError, match="not found in registry"):
			_lookup_model("pkg.missing:Known")


class TestStringForeignKeys:
	def test_bare_string_target_resolves(self, registry_sandbox):
		target = registry_sandbox("FkTarget", "pkg.alpha", "fk_target")
		source = registry_sandbox("FkSource", "pkg.alpha", "fk_source", owner=ForeignKeyField(to="FkTarget"))

		assert source._fields["owner"].related_model is target

	def test_qualified_string_target_picks_the_right_module(self, registry_sandbox):
		registry_sandbox("Shared", "pkg.alpha", "shared_alpha")
		beta = registry_sandbox("Shared", "pkg.beta", "shared_beta")
		source = registry_sandbox("Referrer", "pkg.gamma", "referrer", owner=ForeignKeyField(to="pkg.beta:Shared"))

		assert source._fields["owner"].related_model is beta

	def test_ambiguous_string_target_raises_on_use(self, registry_sandbox):
		registry_sandbox("Clash", "pkg.alpha", "clash_alpha")
		registry_sandbox("Clash", "pkg.beta", "clash_beta")
		source = registry_sandbox("ClashRef", "pkg.gamma", "clash_ref", owner=ForeignKeyField(to="Clash"))

		with pytest.raises(FieldValidationError, match="ambiguous"):
			_ = source._fields["owner"].related_model
