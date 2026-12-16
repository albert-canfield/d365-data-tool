// Runtime state shared by the host and the code generated for each script (public so the
// generated buffer / variable classes can call it).
using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Text.Json;

namespace D365Compat
{
    public enum ColType
    {
        String, Int32, Int64, Int16, Byte, Decimal, Double, Single, Boolean, DateTime, Guid, Bytes, Object
    }

    public sealed class Column
    {
        public string Name;
        public string Property;
        public ColType Type;
    }

    /// <summary>Hard-coded Windows paths mapped to local folders.</summary>
    public static class Paths
    {
        internal static readonly List<KeyValuePair<string, string>> Map_ = new List<KeyValuePair<string, string>>();

        static string Norm(string p) => p.Replace('/', '\\').TrimEnd('\\') + "\\";

        public static string Map(string path)
        {
            if (string.IsNullOrEmpty(path)) return path;
            string probe = path.Replace('/', '\\');
            foreach (var kv in Map_)
            {
                string from = Norm(kv.Key);
                if (probe.StartsWith(from, StringComparison.OrdinalIgnoreCase)
                    || string.Equals(probe.TrimEnd('\\') + "\\", from, StringComparison.OrdinalIgnoreCase))
                {
                    string rest = probe.Length > from.Length ? probe.Substring(from.Length) : "";
                    rest = rest.Replace('\\', Path.DirectorySeparatorChar);
                    if (rest.Length > 0) return Path.Combine(kv.Value, rest);
                    bool dir = path.EndsWith("\\", StringComparison.Ordinal) || path.EndsWith("/", StringComparison.Ordinal);
                    return dir ? kv.Value.TrimEnd(Path.DirectorySeparatorChar) + Path.DirectorySeparatorChar : kv.Value;
                }
            }
            if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows) && path.IndexOf('\\') >= 0)
            {
                foreach (var kv in Map_)
                    if (path.StartsWith(kv.Value, StringComparison.Ordinal))
                        return path.Replace('\\', '/');
            }
            if (!RuntimeInformation.IsOSPlatform(OSPlatform.Windows) && LooksWindows(path))
                throw new DirectoryNotFoundException(
                    "'" + path + "' is a Windows path; add a path_map entry for it (e.g. '"
                    + path.Substring(0, 3) + "' -> a local folder).");
            return path;
        }

        internal static bool LooksWindows(string p) =>
            p.Length >= 3 && char.IsLetter(p[0]) && p[1] == ':' && (p[2] == '\\' || p[2] == '/')
            || p.StartsWith("\\\\", StringComparison.Ordinal);

        internal static string MapPrefixOnly(string path)
        {
            string probe = path.Replace('/', '\\');
            foreach (var kv in Map_)
            {
                string from = Norm(kv.Key);
                if (probe.StartsWith(from, StringComparison.OrdinalIgnoreCase)
                    || string.Equals(probe.TrimEnd('\\') + "\\", from, StringComparison.OrdinalIgnoreCase))
                    return Map(path);
            }
            return null;
        }
    }

    /// <summary>One data flow buffer: the input rows (read lazily) or an output's rows.</summary>
    public sealed class BufferState
    {
        public readonly Column[] Columns;
        internal object[] Current;
        internal long RowNumber;
        internal bool Ended;
        readonly Func<object[]> _next;      // input: next row or null
        readonly int[] _emit;               // indexes emitted, in output order
        readonly string _output;            // output name for emitted rows
        readonly bool _sync;                // input buffer feeding a synchronous output
        bool _drop;

        internal BufferState(Column[] columns, Func<object[]> next, int[] emit, string output, bool sync, long rowOffset = 0)
        {
            Columns = columns;
            RowNumber = rowOffset;
            _next = next;
            _emit = emit;
            _output = output;
            _sync = sync;
        }

        public bool NextRow()
        {
            FlushCurrent();
            if (Ended) return false;
            var row = _next();
            if (row == null)
            {
                Ended = true;
                Current = null;
                return false;
            }
            Current = row;
            RowNumber++;
            Host.CurrentRow = RowNumber;
            return true;
        }

        internal void DropCurrent() => _drop = true;

        void FlushCurrent()
        {
            if (Current != null && (_sync || _next == null) && !_drop && _emit != null)
                Host.EmitRow(_output, Current, _emit, Columns);
            _drop = false;
            if (_next == null) Current = null;
        }

        public void AddRow()
        {
            if (_next != null) throw new InvalidOperationException("AddRow is for output buffers.");
            FlushCurrent();
            Current = new object[Columns.Length];
            RowNumber++;
        }

        public void SetEndOfRowset()
        {
            FlushCurrent();
            Ended = true;
        }

        internal void Finish()
        {
            if (_next == null) FlushCurrent();
        }

        public bool EndOfRowset() => _next != null ? true : Ended;

        public bool IsNull(int i) => Cur()[i] == null;

        public void SetNull(int i) => Cur()[i] = null;

        object[] Cur()
        {
            if (Current == null)
                throw new InvalidOperationException(_next == null
                    ? "Call AddRow() on the output buffer before setting its columns."
                    : "No current row (call NextRow() first).");
            return Current;
        }

        public T Get<T>(int i)
        {
            var v = Cur()[i];
            if (v == null) throw new Microsoft.SqlServer.Dts.Pipeline.ColumnIsNullException(Columns[i].Property);
            if (v is T t) return t;
            return (T)Values.Convert(v, Values.TypeOf(typeof(T)));
        }

        public void Set(int i, object value) => Cur()[i] = value;
    }

    /// <summary>JSON values in and out, typed like SSIS columns.</summary>
    public static class Values
    {
        public static ColType Parse(string name)
        {
            switch ((name ?? "string").Trim().ToLowerInvariant())
            {
                case "int": case "int32": case "integer": case "i4": return ColType.Int32;
                case "long": case "int64": case "bigint": case "i8": return ColType.Int64;
                case "short": case "int16": case "i2": return ColType.Int16;
                case "byte": case "ui1": return ColType.Byte;
                case "decimal": case "numeric": case "money": case "currency": case "cy": return ColType.Decimal;
                case "double": case "real": case "float": case "r8": return ColType.Double;
                case "single": case "r4": return ColType.Single;
                case "bool": case "boolean": return ColType.Boolean;
                case "datetime": case "date": case "timestamp": case "dbtimestamp": return ColType.DateTime;
                case "guid": case "uniqueidentifier": return ColType.Guid;
                case "bytes": case "binary": case "blob": return ColType.Bytes;
                case "object": return ColType.Object;
                default: return ColType.String;
            }
        }

        public static string ClrName(ColType t)
        {
            switch (t)
            {
                case ColType.Int32: return "System.Int32";
                case ColType.Int64: return "System.Int64";
                case ColType.Int16: return "System.Int16";
                case ColType.Byte: return "System.Byte";
                case ColType.Decimal: return "System.Decimal";
                case ColType.Double: return "System.Double";
                case ColType.Single: return "System.Single";
                case ColType.Boolean: return "System.Boolean";
                case ColType.DateTime: return "System.DateTime";
                case ColType.Guid: return "System.Guid";
                case ColType.Bytes: return "System.Byte[]";
                case ColType.Object: return "System.Object";
                default: return "System.String";
            }
        }

        public static ColType TypeOf(Type t)
        {
            if (t == typeof(int)) return ColType.Int32;
            if (t == typeof(long)) return ColType.Int64;
            if (t == typeof(short)) return ColType.Int16;
            if (t == typeof(byte)) return ColType.Byte;
            if (t == typeof(decimal)) return ColType.Decimal;
            if (t == typeof(double)) return ColType.Double;
            if (t == typeof(float)) return ColType.Single;
            if (t == typeof(bool)) return ColType.Boolean;
            if (t == typeof(DateTime)) return ColType.DateTime;
            if (t == typeof(Guid)) return ColType.Guid;
            if (t == typeof(byte[])) return ColType.Bytes;
            if (t == typeof(string)) return ColType.String;
            return ColType.Object;
        }

        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;

        public static object FromJson(JsonElement e, ColType t)
        {
            switch (e.ValueKind)
            {
                case JsonValueKind.Null:
                case JsonValueKind.Undefined:
                    return null;
                case JsonValueKind.True:
                case JsonValueKind.False:
                    return Convert(e.GetBoolean(), t);
                case JsonValueKind.Number:
                    if (t == ColType.Decimal && e.TryGetDecimal(out var dec)) return dec;
                    if (e.TryGetInt64(out var l)) return Convert(l, t);
                    if (t == ColType.String) return e.GetRawText();
                    return Convert(e.GetDouble(), t);
                case JsonValueKind.String:
                    return Convert(e.GetString(), t);
                default:
                    return Convert(e.GetRawText(), t);
            }
        }

        public static object Convert(object v, ColType t)
        {
            if (v == null) return null;
            switch (t)
            {
                case ColType.Object: return v;
                case ColType.String:
                    if (v is string s0) return s0;
                    if (v is bool b0) return b0 ? "True" : "False";
                    if (v is IFormattable f) return f.ToString(null, Inv);
                    return v.ToString();
                case ColType.Boolean:
                    if (v is bool b) return b;
                    if (v is string bs)
                    {
                        bs = bs.Trim();
                        if (bs == "1" || bs.Equals("true", StringComparison.OrdinalIgnoreCase) || bs.Equals("yes", StringComparison.OrdinalIgnoreCase)) return true;
                        if (bs == "0" || bs.Length == 0 || bs.Equals("false", StringComparison.OrdinalIgnoreCase) || bs.Equals("no", StringComparison.OrdinalIgnoreCase)) return false;
                        throw new FormatException("'" + bs + "' is not a boolean");
                    }
                    return System.Convert.ToDouble(v, Inv) != 0;
                case ColType.DateTime:
                    if (v is DateTime dt) return dt;
                    return DateTime.Parse(System.Convert.ToString(v, Inv), Inv, DateTimeStyles.RoundtripKind);
                case ColType.Guid:
                    if (v is Guid g) return g;
                    return Guid.Parse(System.Convert.ToString(v, Inv));
                case ColType.Bytes:
                    if (v is byte[] by) return by;
                    return System.Convert.FromBase64String(System.Convert.ToString(v, Inv));
            }
            if (v is string str)
            {
                str = str.Trim();
                switch (t)
                {
                    case ColType.Int32: return int.Parse(str, NumberStyles.Any, Inv);
                    case ColType.Int64: return long.Parse(str, NumberStyles.Any, Inv);
                    case ColType.Int16: return short.Parse(str, NumberStyles.Any, Inv);
                    case ColType.Byte: return byte.Parse(str, NumberStyles.Any, Inv);
                    case ColType.Decimal: return decimal.Parse(str, NumberStyles.Any, Inv);
                    case ColType.Double: return double.Parse(str, NumberStyles.Any, Inv);
                    case ColType.Single: return float.Parse(str, NumberStyles.Any, Inv);
                }
            }
            if (v is bool bb) v = bb ? 1 : 0;
            switch (t)
            {
                case ColType.Int32: return System.Convert.ToInt32(v, Inv);
                case ColType.Int64: return System.Convert.ToInt64(v, Inv);
                case ColType.Int16: return System.Convert.ToInt16(v, Inv);
                case ColType.Byte: return System.Convert.ToByte(v, Inv);
                case ColType.Decimal: return System.Convert.ToDecimal(v, Inv);
                case ColType.Double: return System.Convert.ToDouble(v, Inv);
                case ColType.Single: return System.Convert.ToSingle(v, Inv);
            }
            return v;
        }

        public static void Write(Utf8JsonWriter w, object v)
        {
            switch (v)
            {
                case null: w.WriteNullValue(); break;
                case string s: w.WriteStringValue(s); break;
                case bool b: w.WriteBooleanValue(b); break;
                case int i: w.WriteNumberValue(i); break;
                case long l: w.WriteNumberValue(l); break;
                case short sh: w.WriteNumberValue(sh); break;
                case byte by: w.WriteNumberValue(by); break;
                case decimal d: w.WriteNumberValue(d); break;
                case double db:
                    if (double.IsNaN(db) || double.IsInfinity(db)) w.WriteNullValue(); else w.WriteNumberValue(db);
                    break;
                case float f:
                    if (float.IsNaN(f) || float.IsInfinity(f)) w.WriteNullValue(); else w.WriteNumberValue(f);
                    break;
                case DateTime dt: w.WriteStringValue(FormatDate(dt)); break;
                case DateTimeOffset dto: w.WriteStringValue(dto.ToString("o", Inv)); break;
                case Guid g: w.WriteStringValue(g.ToString("D")); break;
                case byte[] bytes: w.WriteStringValue(System.Convert.ToBase64String(bytes)); break;
                case IFormattable fm: w.WriteStringValue(fm.ToString(null, Inv)); break;
                default: w.WriteStringValue(v.ToString()); break;
            }
        }

        public static string FormatDate(DateTime dt)
        {
            string s = dt.ToString(dt.Millisecond != 0 ? "yyyy-MM-dd'T'HH:mm:ss.fff" : "yyyy-MM-dd'T'HH:mm:ss", Inv);
            return dt.Kind == DateTimeKind.Utc ? s + "Z" : s;
        }

        public static ColType Infer(JsonElement e)
        {
            switch (e.ValueKind)
            {
                case JsonValueKind.True:
                case JsonValueKind.False:
                    return ColType.Boolean;
                case JsonValueKind.Number:
                    if (e.TryGetInt32(out _)) return ColType.Int32;
                    if (e.TryGetInt64(out _)) return ColType.Int64;
                    return ColType.Double;
                default:
                    return ColType.String;
            }
        }
    }
}
