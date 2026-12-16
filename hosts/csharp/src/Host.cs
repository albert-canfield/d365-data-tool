using System;
using System.Buffers;
using System.Collections.Generic;
using System.IO;
using System.Text.Json;

namespace D365Compat
{
    /// <summary>Run-wide state: the protocol writer, job variables, connections, events.</summary>
    public static class Host
    {
        static Stream _out;
        static readonly ArrayBufferWriter<byte> _buf = new ArrayBufferWriter<byte>(4096);
        static readonly object _lock = new object();
        static readonly byte[] Newline = { (byte)'\n' };

        internal static readonly Dictionary<string, object> Vars = new Dictionary<string, object>(StringComparer.OrdinalIgnoreCase);
        internal static readonly Dictionary<string, ColType> VarTypes = new Dictionary<string, ColType>(StringComparer.OrdinalIgnoreCase);
        internal static readonly Dictionary<string, string> Connections_ = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        internal static readonly List<string> Errors = new List<string>();
        internal static bool SkipErrors;
        public static bool Resumed;
        internal static long Skipped;
        public static long CurrentRow;
        public static string Phase = "";

        internal static void Init(Stream output) => _out = output;

        internal static void Emit(Action<Utf8JsonWriter> body)
        {
            lock (_lock)
            {
                _buf.Clear();
                using (var w = new Utf8JsonWriter(_buf))
                {
                    w.WriteStartObject();
                    body(w);
                    w.WriteEndObject();
                }
                _out.Write(_buf.WrittenSpan);
                _out.Write(Newline, 0, 1);
            }
        }

        internal static void Flush()
        {
            lock (_lock) _out.Flush();
        }

        public static void Log(string text) => Emit(w => w.WriteString("log", text ?? ""));

        internal static void EmitRow(string output, object[] values, int[] order, Column[] cols)
        {
            Emit(w =>
            {
                if (output != null) w.WriteString("o", output);
                w.WriteStartArray("r");
                foreach (var i in order) Values.Write(w, i < 0 ? null : values[i]);
                w.WriteEndArray();
            });
        }

        public static void FireError(string source, string text)
        {
            string msg = string.IsNullOrEmpty(source) ? text : source + ": " + text;
            Errors.Add(msg);
            Log("error: " + msg);
        }

        public static void FireWarning(string source, string text) =>
            Log("warning: " + (string.IsNullOrEmpty(source) ? text : source + ": " + text));

        public static void FireInformation(string source, string text) =>
            Log(string.IsNullOrEmpty(source) ? text : source + ": " + text);

        static string Key(string name)
        {
            if (name == null) return "";
            int i = name.LastIndexOf("::", StringComparison.Ordinal);
            string key = i >= 0 ? name.Substring(i + 2) : name;
            return key.TrimStart('$', '@').Trim('[', ']');
        }

        public static bool HasVar(string name) => Vars.ContainsKey(Key(name));

        public static object GetVar(string name)
        {
            if (!Vars.TryGetValue(Key(name), out var v))
                throw new KeyNotFoundException("The variable '" + name + "' is not a job var.");
            return v;
        }

        public static T GetVar<T>(string name)
        {
            var v = GetVar(name);
            if (v == null) return default(T);
            if (v is T t) return t;
            return (T)Values.Convert(v, Values.TypeOf(typeof(T)));
        }

        public static void SetVar(string name, object value)
        {
            string k = Key(name);
            if (!Vars.ContainsKey(k))
                throw new KeyNotFoundException("The variable '" + name + "' is not a job var.");
            Vars[k] = value;
        }

        public static string Connection(string name)
        {
            if (Connections_.TryGetValue(name ?? "", out var cs)) return Paths.MapPrefixOnly(cs) ?? cs;
            throw new KeyNotFoundException("The connection '" + name + "' is not set (add it under the script's connections).");
        }

        internal static IEnumerable<string> ConnectionNames => Connections_.Keys;

        /// <summary>Runs one row's code; with on_error: skip a failing row is logged and dropped.</summary>
        public static void ProcessRow(Action body, Microsoft.SqlServer.Dts.Pipeline.ScriptBuffer buffer)
        {
            if (!SkipErrors)
            {
                body();
                return;
            }
            try
            {
                body();
            }
            catch (Exception e)
            {
                Skipped++;
                var (msg, _) = ScriptErrors.Describe(e);
                Emit(w =>
                {
                    w.WriteStartObject("skip");
                    w.WriteNumber("row", CurrentRow);
                    w.WriteString("message", msg);
                    w.WriteEndObject();
                });
                buffer.D365State.DropCurrent();
            }
        }
    }
}
