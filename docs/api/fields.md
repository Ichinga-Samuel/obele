# Fields

A field is declared as a class attribute of a model. It defines the column
(name, SQL type, constraints, default, index), converts values between Python
and SQLite, and validates them.

`Field` is the base class and documents the options every field accepts. The
other classes on this page add a Python type, and some add options of their
own.

::: obele.Field

## Text and numbers

::: obele.TextField

::: obele.IntegerField

::: obele.RealField

::: obele.DecimalField

::: obele.BooleanField

## Dates and times

::: obele.DateTimeField

::: obele.DateField

::: obele.TimeField

::: obele.TimestampField

## Validated text

::: obele.EmailField

::: obele.SlugField

::: obele.IPAddressField

## Identifiers and choices

::: obele.UUIDField

::: obele.EnumField

## Structured and binary data

::: obele.JSONField

::: obele.PickleField

::: obele.BlobField

## Relationships

::: obele.ForeignKeyField
