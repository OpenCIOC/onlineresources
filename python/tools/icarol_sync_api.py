import argparse
import os
import operator
import sys
import traceback
import typing as t
from io import StringIO
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal

from simple_icarol_api import ICarolClient, model
from lxml import etree

try:
    import cioc  # NOQA
except ImportError:
    sys.path.append(os.path.dirname(os.path.dirname(__file__)))


from cioc.core import constants as const
from cioc.core import syslanguage

if t.TYPE_CHECKING:
    from pyodbc import Connection, Row, Cursor


const.update_cache_values()

from tools.toolslib import (
    ArgsType,
    Context,
    FileWriteDetector,
    get_config_item,
    email_log,
    drain_pending_email,
)


@dataclass
class ProgramAtSiteInfo:
    site_num: str
    record_details: dict
    site_id: t.Optional[int] = None
    program_at_site_name: t.Optional[str] = None
    program_at_site_id: t.Optional[int] = None


@dataclass
class RecordInfo:
    record: model.ResourceDetails
    related_sites: list[ProgramAtSiteInfo]


def make_min_age_matcher(
    field: model.CustomFieldDefinition,
) -> t.Callable[[list[str]], list[str]]:
    decimal_values = {Decimal(x.label): x.label for x in field.possibleValues}

    def min_age_matcher(values: list[str]):
        return [
            min((y[1] for y in decimal_values.items() if y[0] >= Decimal(x)), default=x)
            for x in values
        ]

    return min_age_matcher


def make_max_age_matcher(
    field: model.CustomFieldDefinition,
) -> t.Callable[[list[str]], list[str]]:
    decimal_values = {Decimal(x.label): x.label for x in field.possibleValues}

    def max_age_matcher(values: list[str]):
        return [
            min((y[1] for y in decimal_values.items() if y[0] >= Decimal(x)), default=x)
            for x in values
        ]

    return max_age_matcher


@dataclass
class MyArgsType(ArgsType):
    client: ICarolClient = field(default_factory=lambda: ICarolClient("localhost", ""))
    dbinfo: list[model.DatabaseInfo] = field(default_factory=list)
    dbid: int = -1
    fields: model.ResourceDefinition = field(default_factory=model.ResourceDefinition)
    fields_matchers: dict[str, t.Callable[[list[str]], list[str]]] = field(
        default_factory=dict
    )
    idmap: dict[tuple[str, str], t.Optional[int]] = field(default_factory=dict)
    id_generator: t.Optional[t.Iterator[int]] = field(
        default_factory=lambda: iter(range(12_000_000, 15_000_000))
    )
    skip_unknown_value_fields: t.Iterable[str] = field(default_factory=list)
    unknown_fields_value_options_shown: set[str] = field(default_factory=set)
    failed_records: StringIO = field(default_factory=StringIO)


def prepare_client(args: MyArgsType) -> None:
    host = get_config_item(args, "icarol_export_api_host", "apitest.icarol.com")
    token = get_config_item(args, "icarol_export_api_token", "")
    if not token:
        raise Exception("No API Token Configured")

    assert host

    args.client = ICarolClient(host, token)
    args.dbinfo = args.client.database_info()
    args.dbid = args.dbinfo[0].id

    fields = args.fields = args.client.get_custom_fields(args.dbid)
    if args.test:
        print(args.fields)

    args.fields_matchers = {
        # TODO: should this be defensive about the existence of the field?
        "Minimum Age": make_min_age_matcher(fields.label_to_field["Minimum Age"]),
        "Maximum Age": make_max_age_matcher(fields.label_to_field["Maximum Age"]),
    }

    args.skip_unknown_value_fields = [
        x
        for x in get_config_item(
            args, "icarol_export_api_skip_unknown_value_fields", ""
        ).split(",")
        if x
    ]
    args.idmap = {}


def get_changes_to_send(conn: "Connection") -> list["Row"]:
    sql = "EXEC sp_CIC_iCarolExport_l"
    return conn.execute(sql).fetchall()


def get_deletes_to_send(conn: "Connection") -> "Cursor":
    sql = "EXEC sp_CIC_iCarolExport_Deleted_l"
    return conn.execute(sql)


def parse_sub_xml(
    element: etree._Element,
) -> t.Union[list[t.Union[dict[str, t.Any], str]], dict[str, t.Any], str, None]:
    if element.get("_empty_list", "") == "1":
        return []

    if len(element) and element[0].tag == "item":
        return t.cast(
            list[t.Union[dict[str, t.Any], str]],
            [parse_sub_xml(sub) for sub in element],
        )
    if element.text and not element.keys() and not len(element):
        val = element.text.strip()
        if val == "__null_sentinel__":
            return None
        return val

    base = {
        k: None if v == "__null_sentinel__" else v for k, v in element.attrib.items()
    }
    for sub in element:
        base[sub.tag] = t.cast(str, parse_sub_xml(sub))

    return t.cast(dict[str, t.Any], base)


def fix_custom_fields(args: MyArgsType, records: list[dict], num: str):
    assert args.fields  # appease type system
    for record in records:
        for custom in record.get("customFields", []):
            field = args.fields.label_to_field[custom["label"]]
            custom["id"] = field.id
            skip_if_unknown = False
            if custom["label"] in (args.skip_unknown_value_fields or []):
                skip_if_unknown = True
            selected_values: list[str] = custom.get("selectedValues")
            if not selected_values:
                continue

            if (
                custom_matcher := args.fields_matchers.get(custom["label"])
            ) is not None:
                selected_values = custom_matcher(selected_values)

            if skip_if_unknown:
                keep: list[str] = []
                skip: list[str] = []
                for x in selected_values:
                    if x in field.label_to_id:
                        keep.append(x)
                    else:
                        skip.append(x)

                selected_values = keep
                if skip:
                    print(
                        f"Warning: skipping unknown values for custom field '{custom['label']}' on {record['type']} {num}: {', '.join(skip)}"
                    )
                    if custom["label"] not in args.unknown_fields_value_options_shown:
                        args.unknown_fields_value_options_shown.add(custom["label"])
                        print(
                            f"Possible values for custom field '{custom['label']}' are: {field.label_to_id.keys()}",
                            file=args.failed_records,
                        )
            try:
                custom["selectedValues"] = {
                    str(field.label_to_id[x]): x for x in selected_values
                }
            except KeyError as e:
                if custom["label"] not in args.unknown_fields_value_options_shown:
                    args.unknown_fields_value_options_shown.add(custom["label"])
                    print(
                        f"Possible values for custom field '{custom['label']}' are: {field.label_to_id.keys()}",
                        file=args.failed_records,
                    )

                raise Exception(
                    f"Unable to map value '{e.args[0]}' to a custom field selection for {custom['label']} on {record['type']} {num}."
                )


def parse_related_records(
    args: MyArgsType, record: dict[str, t.Any], num: str
) -> RecordInfo:
    related_sites = []
    agency_related = []
    for related in record.pop("related", []):
        related_num = related.pop("uniquePriorID")
        external_id = related.get("id")
        name = related.pop("name", None)
        if external_id is None:
            try:
                external_id = related["id"] = args.idmap[(related_num, related["type"])]
            except KeyError:
                raise Exception(
                    f"While parsing related records, can't build relationship to {related['type']} {related_num} for {record['type']} {num} because there is no known ICarol ID"
                )
        else:
            external_id = related["id"] = int(external_id, 10)

        if related["type"] == "Agency":
            agency_related.append(related)
        else:
            details = {
                k: v
                for k, v in related.items()
                if k
                not in [
                    "databaseID",
                    "id",
                    "uniquePriorID",
                    "names",
                    "isLinkOnly",
                    "related",
                ]
            }
            details["type"] = "ProgramAtSite"
            fix_custom_fields(args, [details], num)
            related_sites.append(
                ProgramAtSiteInfo(related_num, details, external_id, name)
            )

    record["related"] = agency_related

    return RecordInfo(
        model.ResourceDetails(databaseID=args.dbid, **record), related_sites
    )


def parse_change_to_model(
    args: MyArgsType, datachange: str, num: str
) -> list[RecordInfo]:
    xdoc = etree.fromstring(datachange)

    records = t.cast(list[dict[str, t.Any]], parse_sub_xml(xdoc))
    fix_custom_fields(args, records, num)

    return [parse_related_records(args, x, num) for x in records]


def make_program_at_site(
    args: MyArgsType,
    num: str,
    name: str,
    agency_id: int | None,
    site_id: int,
    program_id: int,
    record_details: dict,
    program_at_site_id: model.APIOptional[int] = model.unset_value,
) -> int:
    related = []
    if agency_id:
        related.append(model.RelatedRecordInfo(id=agency_id))

    related.extend(
        [
            model.RelatedRecordInfo(id=site_id),
            model.RelatedRecordInfo(id=program_id),
        ]
    )

    # record_details will contain id, but we want to set it to program_at_site_id instead
    # if adding items directly here make sure to update exclusion in parse_related_records
    program_at_site = model.ResourceDetails(
        databaseID=args.dbid,
        id=program_at_site_id,
        uniquePriorID=num,
        names=[],
        isLinkOnly=True,
        related=related,
        **record_details,
    )
    if program_at_site_id is not model.unset_value and program_at_site_id is not None:
        if not args.test:
            args.client.update_resource(program_at_site_id, program_at_site)
    else:
        if not args.test:
            result = args.client.create_resource(program_at_site)
            program_at_site_id = result["id"]
        else:
            program_at_site_id = next(args.id_generator)

    if args.test:
        print(program_at_site.to_dict())

    return program_at_site_id


def update_program_at_sites(
    args: MyArgsType,
    record_id: int,
    agency_id: int | None,
    external_ids: list[str],
    related_sites: list[ProgramAtSiteInfo],
    num: str,
) -> bool:
    record_had_error = False
    program_at_site_ids = defaultdict(list)
    for site_num, prog_at_site_id in (x.split("/") for x in external_ids):
        program_at_site_ids[site_num].append(prog_at_site_id)

    # there was an issue where we created too many ProgramAtSite entries for a pair of program to site.
    # extra links allows for cleanup of unexpected duplicated links
    extra_links = []
    linked_site_nums = set()
    for prog_at_site in related_sites:
        try:
            site_id = (
                prog_at_site.site_id or args.idmap[(prog_at_site.site_num, "Site")]
            )
        except KeyError:
            record_had_error = True
            # TODO should this one just skip this program_at_site. We've already synced a program
            # so this would leak a program?
            # This won't be reached because it's alredy checked during initial parse
            print(
                f"While updating program at site, can't build relationship to Site {prog_at_site.site_num} for Program {num} because there is no known ICarol ID",
                file=sys.stderr,
            )
            continue

        program_at_site_id = program_at_site_ids.get(
            prog_at_site.site_num, [model.unset_value]
        )
        if len(program_at_site_id) > 1:
            program_at_site_id.sort(key=lambda x: int(x, 10))

        try:
            prog_at_site.program_at_site_id = make_program_at_site(
                args,
                num,
                prog_at_site.program_at_site_name,
                agency_id,
                site_id,
                record_id,
                prog_at_site.record_details,
                program_at_site_id[0],
            )
        except Exception as e:
            record_had_error = True
            if prog_at_site.program_at_site_id is model.unset_value:
                prog_at_site.program_at_site_id = None

            # traceback.print_exc(file=sys.stderr)
            print(
                f"Failed to create/update ProgramAtSite {prog_at_site.site_num}/{prog_at_site.program_at_site_id} for Program {num} due to an error.",
                "This may have leaked a ProgramAtSite record.",
                e,
                file=sys.stderr,
            )

        linked_site_nums.add(prog_at_site.site_num)
        extra_links.extend((prog_at_site.site_num, id) for id in program_at_site_id[1:])

    deleted_site_links = [
        (site_num, id)
        for site_num, id_list in program_at_site_ids.items()
        for id in id_list
        if site_num not in linked_site_nums
    ] + extra_links
    for site_num, prog_at_site_id in deleted_site_links:
        if not args.test:
            try:
                args.client.delete_resource(prog_at_site_id)
            except Exception as e:
                record_had_error = True
                print(
                    f"Failed to delete ProgramAtSite {site_num}/{prog_at_site_id} for Program {num} due to an error.",
                    "This may have leaked a ProgramAtSite record.",
                    e,
                    file=sys.stderr,
                )
        else:
            print(f"would delete program at site {prog_at_site_id} for {site_num}")

    return record_had_error


def sync_record(
    args: MyArgsType,
    record_num: str,
    external_id: t.Optional[str],
    olscode: str,
    datachange: str,
) -> tuple[t.Optional[str], bool] | tuple[t.Optional[str], bool, bool, bool]:
    record_had_error = False
    try:
        record_languages = parse_change_to_model(args, datachange, record_num)
    except Exception as e:
        print(
            f"Failed to create/update {olscode} {record_num} with {external_id} due to an error.",
            e,
            file=sys.stderr,
        )
        print(
            f"Failed to create/update {olscode} {record_num} with {external_id} due to a change parse error.",
            # traceback.format_exc(chain=False),
            e,
            datachange,
            file=args.failed_records,
        )
        return external_id, True

    record_id, *external_ids = (external_id or "").split(";")
    if record_id:
        record_id = int(record_id, 10)
    else:
        record_id = None

    external_ids = [x.strip() for x in external_ids if x.strip()]

    for record_lang in record_languages:
        isnew = record_id is None
        record = record_lang.record
        try:
            if not isnew:
                record.id = record_id
                if not args.test:
                    args.client.update_resource(record.id, record)
            else:
                if not args.test:
                    result = args.client.create_resource(record)
                    record_id = result["id"]
                else:
                    record_id = next(args.id_generator)

            if args.test:
                print(isnew, record.to_dict())

        except Exception as e:
            record_had_error = True
            msg = f"Failed to {'create' if isnew else 'update'} {record.type} {record_num}/{record_id}/{record.cultureCode} due to an error."
            print(msg, e, file=sys.stderr)
            print(msg, e, record.to_dict(), file=args.failed_records)
            if e.args:
                errcode = str(e.args[0])
                if errcode == "Postcode Error":
                    return None, record_had_error, True, False
                if errcode == "City Error":
                    return None, record_had_error, False, True

            return None, record_had_error

    if record_id:
        try:
            record = record_languages[0].record
            args.idmap[(record_num, record.type)] = record_id

            related_sites = record_languages[0].related_sites
            if olscode in ("SERVICE", "TOPIC"):
                try:
                    agency_id = record.related[0].id
                except IndexError:
                    agency_id = None
                program_at_site_had_error = False
                try:
                    program_at_site_had_error = update_program_at_sites(
                        args,
                        record_id,
                        agency_id,
                        external_ids,
                        related_sites,
                        record_num,
                    )
                except Exception as e:
                    record_had_error = True
                    msg = (
                        f"Error encountered while attempting to sync program_at_site information for {record_num}/{record_id}. This may have leaked ids.",
                    )
                    print(
                        msg,
                        e,
                        file=sys.stderr,
                    )
                    tb = traceback.format_exc()
                    print(
                        msg,
                        tb,
                        external_ids,
                        related_sites,
                        record.to_dict(),
                        file=args.failed_records,
                    )

                record_had_error = record_had_error or program_at_site_had_error

            new_external_id = ";".join(
                [str(record_id)]
                + [
                    f"{x.site_num}/{x.program_at_site_id}"
                    for x in sorted(related_sites, key=operator.attrgetter("site_num"))
                    if x.program_at_site_id
                ]
            )
            return new_external_id, record_had_error
        except Exception as e:
            record_had_error = True
            tb = traceback.format_exc()
            msg = f"Error encountered while attempting to sync program_at_site information for {record_num}/{record_id}. This may have leaked ids."
            print(
                msg,
                e,
                file=sys.stderr,
            )
            print(
                msg,
                tb,
                external_ids,
                record_languages[0].related_sites,
                record_languages[0].record.to_dict(),
                file=args.failed_records,
            )
            return None, record_had_error

    return None, record_had_error


def mark_change_completed(
    args: MyArgsType,
    conn: "Connection",
    record_num: str,
    external_id: t.Optional[str],
    olscode: str,
    export_date: datetime | None,
    postal_code_error: bool,
    city_error: bool,
    other_error: bool,
) -> None:
    if args.test:
        print(
            f"mark complete {record_num}, {external_id}, {olscode}, {postal_code_error}, {city_error}, {other_error}"
        )
    else:
        try:
            conn.execute(
                "EXEC sp_CIC_iCarolExport_u ?, ?, ?, ?, ?, ?, ?",
                record_num,
                olscode,
                external_id,
                export_date,
                postal_code_error,
                city_error,
                other_error,
            )
        except Exception as e:
            msg = f"Error encountered while attempting to call sp_CIC_iCarolExport_u for {olscode} {record_num} with {external_id}. This may have leaked ids."
            print(
                msg,
                e,
                file=sys.stderr,
            )
            print(
                msg,
                e,
                [
                    record_num,
                    olscode,
                    external_id,
                    export_date,
                    postal_code_error,
                    city_error,
                    other_error,
                ],
                file=args.failed_records,
            )
            raise


def sync_iteration(args: MyArgsType, conn: "Connection", export_date: datetime) -> int:
    changes = get_changes_to_send(conn)
    record_had_error = False
    for change in changes:
        new_external_id, record_had_error, *error_flags = sync_record(
            args, change.NUM, change.EXTERNAL_ID, change.OLSCode, change.datachange
        )
        postal_code_error = city_error = False
        if error_flags:
            postal_code_error, city_error = error_flags

        mark_change_completed(
            args,
            conn,
            change.NUM,
            new_external_id,
            change.OLSCode,
            None if record_had_error else export_date,
            postal_code_error,
            city_error,
            record_had_error and not (postal_code_error or city_error),
        )

    return len(changes)


def purge_record(
    args: MyArgsType,
    external_id: int,
    record_type: str,
    record_num: str | None,
):
    try:
        args.client.delete_resource(external_id)
    except Exception as e:
        print(
            f"Failed to purge {record_type} {record_num}/{external_id} due to an error.",
            e,
            file=sys.stderr,
        )
        print(
            f"Failed to purge {record_type} {record_num}/{external_id} due to an error.",
            e,
            file=args.failed_records,
        )


def sync_deletes(args: MyArgsType, conn: "Connection") -> tuple[int, int]:
    cursor = get_deletes_to_send(conn)
    changes = cursor.fetchall()
    cursor.nextset()
    purges = cursor.fetchall()

    for change in changes:
        sync_record(
            args,
            change.NUM,
            change.EXTERNAL_ID,
            change.OLSCode,
            change.datachange,
        )

    for purge in purges:
        purge_record(
            args,
            int(purge.ResourceAgencyNum, 10),
            purge.TaxonomyLevelName,
            purge.UniqueIDPriorSystem,
        )

    return len(changes), len(purges)


def prep_for_export(conn: "Connection") -> "list[Row]":
    return conn.execute("EXEC sp_CIC_iCarolExport_Prep").fetchall()


def template_area_change(change: "Row", langs: dict[int, str]) -> str:
    return f"""
*******************

{change.NUM} - {langs.get(change.LangID, 'Unknown')}
{change.ORG_NAME_FULL}
Modified: {change.MODIFIED_DATE} ({change.MODIFIED_BY})

{change.AREAS_SERVED}"""


def send_area_change_email(args: MyArgsType, area_changes: "list[Row]"):
    if not area_changes:
        return
    to_email = get_config_item(args, "icarol_export_areas_served_email", None)
    langs = {x.LangID: x.LanguageName for x in syslanguage._culture_list}
    stdout = StringIO()
    try:
        print(
            "Areas Served updates since:",
            area_changes[0].SINCE_DATE,
            file=stdout,
        )

        for change in area_changes:
            print(template_area_change(change, langs), file=stdout)

        if to_email:
            subject = "Export to iCarol Areas Served Change%s"
            print(
                f"Sending Areas Served Email to '{to_email}' with subject '{subject % ''}'"
            )
            email_log(
                args,
                stdout,
                subject,
                False,
                "icarol_export",
                to=to_email,
            )
    finally:
        print(stdout.getvalue())


def sync(args: MyArgsType, context: Context) -> None:
    export_date = datetime.now()
    with context.connmgr.get_connection("admin") as conn:
        area_changes = prep_for_export(conn)
        total_changes = 0
        change_count = -1
        while change_count:
            change_count = sync_iteration(args, conn, export_date)
            total_changes += change_count
            if args.test:
                change_count = 0

        print(f"sent {total_changes} records")

        print("Syncing soft deletes")
        delete_count, purge_count = sync_deletes(args, conn)
        print(f"soft deleted {delete_count}, purged {purge_count}")

        # send_area_change_email(args, area_changes)


def parse_args(argv: list[str]) -> MyArgsType:
    parser = argparse.ArgumentParser()
    parser.add_argument(
        "--config", dest="configfile", action="store", default=const._config_file
    )
    parser.add_argument(
        "--test", dest="test", action="store_const", const=True, default=False
    )
    parser.add_argument(
        "--email", dest="email", action="store_const", const=True, default=False
    )
    parser.add_argument(
        "--config-prefix", dest="config_prefix", action="store", default=""
    )

    args = MyArgsType(**vars(parser.parse_args(argv)))
    if args.config_prefix and not args.config_prefix.endswith("."):
        args.config_prefix += "."

    return args


def main(argv):
    args = parse_args(argv)
    context = Context(args)
    capture_io = StringIO()
    retval = 0
    try:
        args.config = context.config
    except Exception:
        sys.stderr.write("ERROR: Could not process config file:\n")
        sys.stderr.write(traceback.format_exc())
        return 2

    if args.email:
        if not get_config_item(args, "icarol_export_notify_emails", None):
            sys.stderr.write(
                "ERROR: No value for icarol_export_notify_emails set in config\n"
            )
            return 3
        else:
            sys.stdout = capture_io
            sys.stderr = sys.stdout

    sys.stderr = FileWriteDetector(sys.stderr)

    try:
        prepare_client(args)
        sync(args, context)
    except Exception:
        traceback.print_exc(file=sys.stderr)

    if sys.stderr.is_dirty():
        retval = 1

    failed_records_data = args.failed_records.getvalue()
    if failed_records_data and not args.email:
        print("\n\nExtra detail for warnings and errors above", file=sys.stdout)
        sys.stdout.write(failed_records_data)
    if args.email:
        email_log(
            args,
            capture_io,
            "ICarol API Sync%s",
            sys.stderr.is_dirty(),
            "icarol_export",
        )
        if failed_records_data:
            email_log(
                args,
                args.failed_records,
                "ICarol API Sync Extra Detail%s",
                True,
                "icarol_export",
            )
        drain_pending_email()

    return retval


if __name__ == "__main__":
    normalstdout = sys.stdout
    normalstderr = sys.stderr
    try:
        sys.exit(main(sys.argv[1:]))
    except Exception:
        sys.stdout = normalstdout
        sys.stderr = normalstderr

        raise
