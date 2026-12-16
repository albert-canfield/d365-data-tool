"""A synthetic package exercising every component type the importer converts."""

from __future__ import annotations

import json

import dtsx_builder as b

SECRET = "SuperSecret123"

MAIN_CS = """using System;
using System.IO;

public class ScriptMain : UserComponent
{
    private const string OutputFile = @"C:\\Out\\cb.csv.partial";
    private StreamWriter writer;

    public override void PreExecute() { writer = new StreamWriter(OutputFile); }

    public override void Input0_ProcessInputRow(Input0Buffer Row)
    {
        if (Row.PriceID_IsNull) { throw new Exception("Missing price id"); }
        writer.WriteLine(Row.CustomerID + "," + Row.PriceID);
    }

    public override void PostExecute() { writer.Close(); }
}
"""


def _load_prices(pkg: b.Package, crm: str) -> b.Flow:
    f = b.Flow("Load Prices")
    src = f.comp(
        "Prices CSV",
        b.T_FF_SOURCE,
        SourceFilePath="C:\\Data\\prices.csv",
        CodePage="1252",
        FirstRowHasHeader="true",
        ColumnDelimiter=",",
        TextQualifier='Double-Quote ( " )',
        SkipFirstNRows="0",
        Variable="",
    )
    so = src.output("Primary Output")
    issue = so.col("Issue", external="Issue")
    cust = so.col("customer_bk", external="customer_bk")
    line = so.col("line_id", external="line_id")
    expected = so.col("expected_value", external="expected_value")

    split = f.comp("Split", "Microsoft.ConditionalSplit")
    si = split.input("Conditional Split Input")
    si.col(issue)
    pl_out = split.output(
        "PriceList",
        sync=si,
        Expression=f'{b.ref(issue)} == "Incorrect price list"',
        FriendlyExpression='[Issue] == "Incorrect price list"',
        EvaluationOrder="0",
    )
    price_out = split.output(
        "Price",
        sync=si,
        Expression=f'{b.ref(issue)} == "Incorrect price"',
        FriendlyExpression='[Issue] == "Incorrect price"',
        EvaluationOrder="1",
    )
    split.output("Conditional Split Default Output", sync=si, IsDefaultOut="true")
    f.path(so, si)

    setpl = f.comp("Set PL", b.T_DERIVED)
    spi = setpl.input("Primary Input")
    spo = setpl.output("Default Output", sync=spi)
    pl = spo.col("PL", Expression='"pl-0001"', FriendlyExpression='"pl-0001"')
    f.path(pl_out, spi)

    contact = f.comp(
        "Contact Update",
        b.T_DV_DEST,
        DestinationEntity="contact",
        ActionType="3",
        RecordMatchingCriteria="3",
        RecordMatchingKeyFields="new_billingid",
        AlternateKey="new_billingid_contact",
        BatchSize="10",
        ConcurrentWritingThreadsInTotal="16",
        IgnoreUnchangedFields="true",
        IgnoreNullValuedFields="false",
        BypassBusinessLogicExecution="CustomSync",
        SuppressCallbackRegistrationExpanderJob="true",
        TentativelyDisableRelevantPlugins="true",
        TentativelyDisableRelevantWorkflows="false",
        TentativelyDisableEntityAuditing="true",
        RemoveInvalidCharacters="true",
        HandlingOfMultipleMatches="2",
    )
    contact.conns["DynamicsCRM"] = crm
    ci = contact.input("Input", disposition="RedirectRow")
    ci.col(cust, external="new_billingid")
    ci.col(pl, external="defaultpricelevelid")
    co = contact.output("Default Output", sync=ci)
    co.col("SavedRecordId", "guid")
    co.col("IsNew", "bool")
    ce = contact.output("Error Output", sync=ci, is_error=True)
    ce.col("ErrorCode", "i4")
    ce.col("ErrorColumn", "i4")
    err_msg = ce.col("ErrorMessage", "nText")
    f.path(spo, ci)

    log = f.comp(
        "Error Log",
        b.T_EXCEL_DEST,
        WorkSheetName="Sheet1",
        DestinationFilePath="C:\\Logs\\errors.xlsx",
        WriteMode="1",
    )
    li = log.input("Primary Input")
    li.col(err_msg, external="Error")
    li.col(cust, external="Customer")
    f.path(ce, li)

    lookup = f.comp(
        "Line Lookup",
        b.T_LOOKUP,
        TargetObject="new_subscriptionline",
        CacheMode="2",
        MaxReturnedMatches="0",
        Query="",
        Conditions=json.dumps(
            [
                {
                    "value": {"input_column_name": "line_id"},
                    "field_name": "new_subscriptionlineid",
                    "data_type": "DT_GUID",
                    "operator": "equal to",
                }
            ]
        ),
    )
    lookup.conns["Premium Service Lookup Connection Manager"] = crm
    lki = lookup.input("Primary Input")
    lki.col(line)
    lko = lookup.output("Default Ouptut", sync=lki)
    lko.col("LookupResult._MatchFound", "bool")
    qty = lko.col("LookupResult.new_quantity", "i4", external="new_quantity")
    cb = lko.col("LookupResult.new_billingid", "wstr", external="new_billingid")
    f.path(price_out, lki)

    calc = f.comp("Calc", b.T_DERIVED)
    cai = calc.input("Primary Input")
    cao = calc.output("Default Output", sync=cai)
    cao.col(
        "SubTotal",
        "numeric",
        Expression=f"(DT_NUMERIC,18,2)((DT_R8){b.ref(qty)} * (DT_R8){b.ref(expected)})",
        FriendlyExpression="(DT_NUMERIC,18,2)((DT_R8)[qty] * (DT_R8)[expected_value])",
    )
    cbid = cao.col(
        "CB-ID",
        "wstr",
        Expression=f'"shop-x-" + SUBSTRING({b.ref(cb)}, FINDSTRING({b.ref(cb)}, "-", 2)'
        f" + 1, LEN({b.ref(cb)}))",
    )
    cao.col("EndDate", "dbTimeStamp", Expression="GetUtcDate()")
    cao.col("Batch", "wstr", Expression="@[User::vBatch]")
    cao.col(
        "Weird",
        "wstr",
        Expression="CODEPOINT(" + b.ref(cb) + ")",
        FriendlyExpression="CODEPOINT([cb])",
    )
    f.path(lko, cai)

    create = f.comp(
        "Create Line",
        b.T_DV_DEST,
        DestinationEntity="new_subscriptionline",
        ActionType="1",
        RecordMatchingCriteria="0",
        BatchSize="10",
        ConcurrentWritingThreadsInTotal="16",
    )
    create.conns["DynamicsCRM"] = crm
    cri = create.input("Input")
    cri.col(qty, external="new_quantity")
    cri.col(cbid, external="new_billingid")
    cro = create.output("Default Output", sync=cri)
    saved = cro.col("SavedRecordId", "guid")
    cro.col("IsNew", "bool")
    f.path(cao, cri)

    mc = f.comp("Multicast", "Microsoft.Multicast")
    mci = mc.input("Multicast Input 1")
    m1 = mc.output("Multicast Output 1", sync=mci)
    m2 = mc.output("Multicast Output 2", sync=mci)
    f.path(cro, mci)

    gset = f.comp("GUID Set", b.T_DERIVED)
    gi = gset.input("Primary Input")
    go = gset.output("Default Output", sync=gi)
    guid = go.col("GUID", "wstr", Expression=f"UPPER((DT_WSTR,36){b.ref(saved)})")
    f.path(m1, gi)

    upd = f.comp(
        "Update New",
        b.T_DV_DEST,
        DestinationEntity="new_subscriptionline",
        ActionType="3",
        RecordMatchingCriteria="1",
        BatchSize="10",
    )
    ui = upd.input("Input", disposition="IgnoreFailure")
    ui.col(saved, external="new_subscriptionlineid")
    ui.col(guid, external="new_subscriptionlineguid")
    upd.output("Default Output", sync=ui).col("SavedRecordId", "guid")
    f.path(go, ui)

    coupon = f.comp(
        "Coupon Lookup",
        b.T_LOOKUP,
        TargetObject="new_coupon",
        Query="",
        Conditions=json.dumps(
            [
                {
                    "value": {"input_column_name": "line_id"},
                    "field_name": "new_subscriptionline",
                    "data_type": "DT_GUID",
                    "operator": "equal to",
                }
            ]
        ),
    )
    cpi = coupon.input("Primary Input")
    cpo = coupon.output("Default Ouptut")
    out_line = cpo.col("line_id", "wstr")
    out_saved = cpo.col("Create Line.SavedRecordId", "guid")
    coupon_id = cpo.col("LookupResult.new_couponid", "guid", external="new_couponid")
    cstate = cpo.col("LookupResult.Cstatecode", "i4", external="statecode")
    cpi.col(line, AsyncDefaultOutputColumnId="#{" + out_line.ref_id + "}")
    cpi.col(saved, AsyncDefaultOutputColumnId="#{" + out_saved.ref_id + "}")
    f.path(m2, cpi)

    split2 = f.comp("Split 2", "Microsoft.ConditionalSplit")
    s2i = split2.input("Conditional Split Input")
    s2i.col(cstate)
    before = split2.output(
        "BeforeToday",
        sync=s2i,
        Expression=f"[ISNULL]({b.ref(cstate)}) ?  FALSE  : ({b.ref(cstate)} == 1)",
        EvaluationOrder="0",
    )
    split2.output("Conditional Split Default Output", sync=s2i, IsDefaultOut="true")
    f.path(cpo, s2i)

    cup = f.comp(
        "Coupon Update",
        b.T_DV_DEST,
        DestinationEntity="new_coupon",
        ActionType="3",
        RecordMatchingCriteria="1",
        BatchSize="10",
    )
    cui = cup.input("Input")
    cui.col(coupon_id, external="new_couponid")
    cui.col(out_saved, external="new_subscriptionline")
    cup.output("Default Output", sync=cui).col("SavedRecordId", "guid")
    f.path(before, cui)
    return f


def _export(pkg: b.Package) -> b.Flow:
    f = b.Flow("Export Billing", disabled=True)
    src = f.comp(
        "Active Lines",
        b.T_DV_SOURCE,
        SourceType="1",
        SourceEntity="",
        BatchSize="2000",
        MaxRowsReturned="0",
        FetchXML='<fetch>\r\n  <entity name="new_subscriptionline">   \r\n'
        '    <attribute name="new_unitprice" />\r\n'
        '    <link-entity name="product" from="productid" to="new_product" '
        'alias="prod"><attribute name="name" /></link-entity>\r\n'
        "  </entity>\r\n</fetch>",
    )
    so = src.output("Primary Output")
    price = so.col("new_unitprice", "decimal", external="new_unitprice")
    name = so.col("prod.name", "wstr", external="prod.name")
    cust = so.col("con.new_billingid", "wstr", external="con.new_billingid")

    unit = f.comp("Unit Price", b.T_DERIVED)
    ui = unit.input("Primary Input")
    uo = unit.output("Default Output", sync=ui)
    inc = uo.col(
        "IncUnit",
        "numeric",
        Expression=(
            f'(DT_NUMERIC,18,2)(((DT_WSTR,200){b.ref(name)} == "2L Cream" || '
            f'(DT_WSTR,200){b.ref(name)} == "1L Cream") ? (DT_R8){b.ref(price)} : '
            f'((DT_WSTR,200){b.ref(name)} == "Eggs" ? '
            f"(DT_R8)(CEILING((DT_R8){b.ref(price)} * 105.0) / 100.0) : "
            f"(DT_R8)((DT_R8){b.ref(price)} + 0.06)))"
        ),
    )
    f.path(so, ui)

    script = f.comp(
        "Generate CSV",
        b.T_SCRIPT,
        ScriptLanguage="CSharp",
        ReadOnlyVariables="User::vBatch",
        ReadWriteVariables="",
    )
    script.arrays["SourceCode"] = [
        "SC_x.csproj",
        "UTF8",
        "<Project/>",
        "main.cs",
        "UTF8",
        MAIN_CS,
        "BufferWrapper.cs",
        "UTF8",
        "// generated",
    ]
    script.arrays["BinaryCode"] = ["SC_x.dll", "TVqQAAMAAAAEAAAA"]
    sci = script.input("Input 0")
    sci.col(cust, name="CustomerID")
    sci.col(inc, name="Price")
    f.path(uo, sci)
    return f


def _residential(pkg: b.Package) -> b.Flow:
    f = b.Flow("Residential")
    src = f.comp(
        "Subs",
        b.T_DV_SOURCE,
        SourceType="1",
        FetchXML='<fetch><entity name="new_subscription">'
        '<attribute name="new_subscriptionid" /></entity></fetch>',
    )
    so = src.output("Primary Output")
    contact = so.col("con.contactid", "guid", external="con.contactid")
    freq = so.col("new_billingfrequency", "i4", external="new_billingfrequency")
    sub = so.col("new_billingid", "wstr", external="new_billingid")

    mc = f.comp("Multicast", "Microsoft.Multicast")
    mi = mc.input("Multicast Input 1")
    m1 = mc.output("Multicast Output 1", sync=mi)
    m2 = mc.output("Multicast Output 2", sync=mi)
    m3 = mc.output("Multicast Output 3", sync=mi)
    f.path(so, mi)

    agg = f.comp("Aggregate", "Microsoft.Aggregate")
    agg_in = agg.input("Aggregate Input 1")
    agg_in.col(contact)
    agg_in.col(freq)
    ao = agg.output("Aggregate Output 1")
    a_contact = ao.col(
        "con.contactid", "guid", AggregationType="0", AggregationColumnId=b.ref(contact)
    )
    a_freq = ao.col(
        "new_billingfrequency", "i4", AggregationType="6", AggregationColumnId=b.ref(freq)
    )
    ao.col("lines", "i8", AggregationType="2", AggregationColumnId="")
    f.path(m1, agg_in)

    sort = f.comp("Sort", "Microsoft.Sort", EliminateDuplicates="false")
    sti = sort.input("Sort Input")
    sti.col(a_contact, NewSortKeyPosition="1", NewComparisonFlags="0")
    sti.col(a_freq, NewSortKeyPosition="2", NewComparisonFlags="0")
    sto = sort.output("Sort Output", is_sorted=True)
    r_contact = sto.col("con.contactid", "guid", sort_key=1, SortColumnId=b.ref(a_contact))
    r_freq = sto.col("new_billingfrequency", "i4", sort_key=2, SortColumnId=b.ref(a_freq))
    f.path(ao, sti)

    sort1 = f.comp("Sort 1", "Microsoft.Sort", EliminateDuplicates="true")
    s1i = sort1.input("Sort Input")
    s1i.col(contact, NewSortKeyPosition="1", NewComparisonFlags="0")
    s1i.col(freq, NewSortKeyPosition="-2", NewComparisonFlags="1")
    s1i.col(sub, NewSortKeyPosition="0")
    s1o = sort1.output("Sort Output", is_sorted=True)
    l_contact = s1o.col("con.contactid", "guid", sort_key=1, SortColumnId=b.ref(contact))
    l_freq = s1o.col("new_billingfrequency", "i4", sort_key=2, SortColumnId=b.ref(freq))
    l_sub = s1o.col("new_billingid", "wstr", SortColumnId=b.ref(sub))
    f.path(m2, s1i)

    mj = f.comp(
        "Merge Join",
        "Microsoft.MergeJoin",
        JoinType="2",
        NumKeyColumns="2",
        TreatNullsAsEqual="true",
    )
    left = mj.input("Merge Join Left Input")
    lc = left.col(l_contact)
    left.col(l_freq)
    ls = left.col(l_sub)
    right = mj.input("Merge Join Right Input")
    right.col(r_contact)
    rf = right.col(r_freq)
    mjo = mj.output("Merge Join Output", is_sorted=True)
    mjo.col("con.contactid", "guid", sort_key=1, InputColumnID="#{" + lc.ref_id + "}")
    j_sub = mjo.col("new_billingid", "wstr", InputColumnID="#{" + ls.ref_id + "}")
    mjo.col("new_billingfrequency (1)", "i4", InputColumnID="#{" + rf.ref_id + "}")
    f.path(s1o, left)
    f.path(sto, right)

    dest = f.comp(
        "Residential CSV",
        b.T_FF_DEST,
        DestinationFilePath="C:\\Out\\res.csv",
        AppendToFile="false",
        FirstRowHasHeader="true",
        ColumnDelimiter=",",
        UseBomEncoding="true",
    )
    di = dest.input("Primary Input")
    di.col(j_sub, external="subscription_id")
    f.path(mjo, di)

    sampler = f.comp("Sampler", "Microsoft.PercentageSampling")
    spi = sampler.input("Sampling Input")
    sampler.output("Sampling Selected Output", sync=spi)
    f.path(m3, spi)
    return f


def build_package() -> str:
    pkg = b.Package("Mini")
    pkg.file_cm("cb.csv", "C:\\Out\\cb.csv", "{00000000-0000-0000-0000-0000000000F1}")
    pkg.file_cm(
        "cb.csv.partial", "C:\\Out\\cb.csv.partial", "{00000000-0000-0000-0000-0000000000F2}"
    )
    crm = pkg.crm_cm(
        "Test CRM",
        f"ServerUrl=https://example.crm.dynamics.com;UserName=svc;Password={SECRET};"
        f"ClientSecret={SECRET}",
    )
    pkg.var("vBatch", "B1")
    pkg.var("vUnused", "")
    load = pkg.add(_load_prices(pkg, crm))
    export = pkg.add(_export(pkg))
    pkg.add(_residential(pkg))
    publish = pkg.rename_task(
        "Publish CSV",
        "{00000000-0000-0000-0000-0000000000F2}",
        "{00000000-0000-0000-0000-0000000000F1}",
    )
    pkg.precedence(export.ref_id, publish)
    pkg.precedence(publish, load.ref_id)
    return pkg.xml()
