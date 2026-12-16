// Protocol, one JSON value per line (UTF-8), the same shape as the Python script worker:
//   stdin:  a header object, then one JSON array per input row (values in input column order).
//           A {"sync": n} line may come between rows (protocol 2).
//   stdout: {"r": [...]} per output row ({"o": name, "r": [...]} for other outputs), {"log": text},
//           {"skip": {row, message}}, {"diagnostics": [...], "ok": bool} (compile),
//           {"vars": {...}} (changed variables), {"synced": n} once the output of every row
//           before a sync was written, {"error": {row, message, traceback, diagnostics}},
//           and finally {"done": rows_read}.
// Protocol 2 (`--version` says "protocol 2"): sync / synced, and the header's `row_offset`
// (input rows done by an earlier attempt; row numbers carry on) and `resumed` (an earlier
// attempt wrote output already, so CreateNewOutputRows is not called again).
// Console output from scripts goes to stderr, which the caller logs.
using System;
using System.Collections.Generic;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Text.Json;
using D365Compat;

namespace D365ScriptHost
{
    internal sealed class Job
    {
        public string Op = "run";
        public string Kind = "component";
        public string Language = "csharp";
        public List<SourceFile> Files = new List<SourceFile>();
        public Port Input;
        public List<Port> Outputs = new List<Port>();
        public long RowOffset;
        public Dictionary<string, string> Connections = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);

        public Port SyncOutput => Outputs.FirstOrDefault(o => o.Synchronous);

        public IEnumerable<Port> AsyncOutputs() => Outputs.Where(o => !o.Synchronous);

        Column[] _inCols;

        /// <summary>The input's columns plus the columns a synchronous output adds.</summary>
        public Column[] InputBufferColumns()
        {
            if (_inCols != null) return _inCols;
            var cols = new List<Column>(Input.Columns);
            var sync = SyncOutput;
            if (sync != null)
                foreach (var c in sync.Columns)
                    if (!cols.Any(x => string.Equals(x.Name, c.Name, StringComparison.OrdinalIgnoreCase)))
                        cols.Add(c);
            Compiler.NameColumns(cols);
            _inCols = cols.ToArray();
            return _inCols;
        }
    }

    internal static class Program
    {
        public const int Protocol = 2;

        public static int Main(string[] args)
        {
            if (args.Contains("--version"))
            {
                Console.WriteLine("d365-script-host " + typeof(Program).Assembly.GetName().Version + " protocol " + Protocol + " .NET " + Environment.Version);
                return 0;
            }
            var stdout = Console.OpenStandardOutput();
            var proto = new BufferedStream(stdout, 1 << 16);
            Console.SetOut(new StreamWriter(Console.OpenStandardError(), new UTF8Encoding(false)) { AutoFlush = true });
            Host.Init(proto);
            var stdin = new StreamReader(Console.OpenStandardInput(), new UTF8Encoding(false));
            int code;
            try
            {
                code = Run(stdin);
            }
            catch (Exception e)
            {
                Fail(null, "the script host failed: " + e.GetType().Name + ": " + e.Message, e.ToString());
                code = 1;
            }
            Host.Flush();
            return code;
        }

        static void Fail(long? row, string message, string trace, List<Diag> diags = null)
        {
            Host.Emit(w =>
            {
                w.WriteStartObject("error");
                if (row.HasValue) w.WriteNumber("row", row.Value); else w.WriteNull("row");
                w.WriteString("message", message);
                w.WriteString("traceback", trace ?? "");
                if (diags != null) WriteDiags(w, "diagnostics", diags);
                w.WriteEndObject();
            });
        }

        static void WriteDiags(Utf8JsonWriter w, string name, List<Diag> diags)
        {
            w.WriteStartArray(name);
            foreach (var d in diags)
            {
                w.WriteStartObject();
                if (d.File != null) w.WriteString("file", d.File); else w.WriteNull("file");
                w.WriteNumber("line", d.Line);
                w.WriteNumber("column", d.Column);
                w.WriteNumber("end_line", d.EndLine);
                w.WriteNumber("end_column", d.EndColumn);
                w.WriteString("id", d.Id);
                w.WriteString("severity", d.Severity);
                w.WriteString("message", d.Message);
                w.WriteEndObject();
            }
            w.WriteEndArray();
        }

        static Column[] Cols(JsonElement e)
        {
            if (e.ValueKind != JsonValueKind.Array) return Array.Empty<Column>();
            var cols = e.EnumerateArray().Select(c => c.ValueKind == JsonValueKind.String
                ? new Column { Name = c.GetString(), Type = ColType.String }
                : new Column
                {
                    Name = c.GetProperty("name").GetString(),
                    Type = Values.Parse(c.TryGetProperty("type", out var t) && t.ValueKind == JsonValueKind.String ? t.GetString() : "string"),
                }).ToArray();
            Compiler.NameColumns(cols);
            return cols;
        }

        static Port PortOf(JsonElement e) => new Port
        {
            Name = e.TryGetProperty("name", out var n) ? n.GetString() : "Output 0",
            Columns = Cols(e.TryGetProperty("columns", out var c) ? c : default),
            Synchronous = e.TryGetProperty("synchronous", out var s) && s.ValueKind == JsonValueKind.True,
        };

        static Job ReadHeader(JsonElement h)
        {
            var job = new Job();
            string S(string k, string d) => h.TryGetProperty(k, out var v) && v.ValueKind == JsonValueKind.String ? v.GetString() : d;
            job.Op = S("op", "run");
            job.Kind = S("kind", "component");
            job.Language = S("language", "csharp") == "vb" ? "vb" : "csharp";
            if (h.TryGetProperty("files", out var files))
                foreach (var f in files.EnumerateArray())
                    job.Files.Add(new SourceFile { Name = f.GetProperty("name").GetString(), Code = f.GetProperty("code").GetString() ?? "" });
            if (job.Files.Count == 0)
                job.Files.Add(new SourceFile { Name = job.Language == "vb" ? "main.vb" : "main.cs", Code = S("code", "") });
            if (h.TryGetProperty("input", out var inp) && inp.ValueKind == JsonValueKind.Object)
                job.Input = new Port { Name = inp.TryGetProperty("name", out var n) ? n.GetString() : "Input 0", Columns = Cols(inp.GetProperty("columns")) };
            if (h.TryGetProperty("outputs", out var outs) && outs.ValueKind == JsonValueKind.Array)
                foreach (var o in outs.EnumerateArray()) job.Outputs.Add(PortOf(o));
            if (job.Input == null)
                foreach (var o in job.Outputs) o.Synchronous = false;
            var types = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
            if (h.TryGetProperty("var_types", out var vt) && vt.ValueKind == JsonValueKind.Object)
                foreach (var p in vt.EnumerateObject()) types[p.Name] = p.Value.GetString();
            if (h.TryGetProperty("vars", out var vars) && vars.ValueKind == JsonValueKind.Object)
                foreach (var p in vars.EnumerateObject())
                {
                    var t = types.TryGetValue(p.Name, out var tn) ? Values.Parse(tn) : Values.Infer(p.Value);
                    Host.VarTypes[p.Name] = t;
                    try { Host.Vars[p.Name] = Values.FromJson(p.Value, t); }
                    catch (Exception) { Host.Vars[p.Name] = Values.FromJson(p.Value, ColType.String); Host.VarTypes[p.Name] = ColType.String; }
                }
            if (h.TryGetProperty("connections", out var cs) && cs.ValueKind == JsonValueKind.Object)
                foreach (var p in cs.EnumerateObject())
                {
                    job.Connections[p.Name] = p.Value.GetString();
                    Host.Connections_[p.Name] = p.Value.GetString();
                }
            if (h.TryGetProperty("path_map", out var pm) && pm.ValueKind == JsonValueKind.Array)
                foreach (var p in pm.EnumerateArray())
                    Paths.Map_.Add(new KeyValuePair<string, string>(p[0].GetString(), p[1].GetString()));
            Paths.Map_.Sort((a, b) => b.Key.Length.CompareTo(a.Key.Length));
            Host.SkipErrors = S("on_error", "fail") == "skip";
            if (h.TryGetProperty("row_offset", out var ro) && ro.ValueKind == JsonValueKind.Number)
                job.RowOffset = Math.Max(0, ro.GetInt64());
            Host.Resumed = h.TryGetProperty("resumed", out var rs) && rs.ValueKind == JsonValueKind.True;
            return job;
        }

        static int Run(StreamReader stdin)
        {
            string headerLine = stdin.ReadLine();
            if (string.IsNullOrWhiteSpace(headerLine)) headerLine = "{}";
            using var doc = JsonDocument.Parse(headerLine);
            var job = ReadHeader(doc.RootElement);
            var initial = Host.Vars.ToDictionary(kv => kv.Key, kv => kv.Value, StringComparer.OrdinalIgnoreCase);

            var compiled = Compiler.Compile(job, job.Op != "compile");
            if (job.Op == "compile")
            {
                Host.Emit(w =>
                {
                    WriteDiags(w, "diagnostics", compiled.Diagnostics);
                    w.WriteBoolean("ok", compiled.Ok);
                });
                Host.Emit(w => w.WriteNumber("done", 0));
                return 0;
            }
            if (!compiled.Ok)
            {
                var first = compiled.Diagnostics.FirstOrDefault(d => d.Severity == "error");
                Fail(null, "the script does not compile: " + first, "", compiled.Diagnostics);
                return 1;
            }
            foreach (var d in compiled.Diagnostics.Take(20))
                Host.Log("compile " + d.Severity + ": " + d);

            Assembly asm;
            try
            {
                asm = Compiler.Load(compiled, out _);
            }
            catch (Exception e)
            {
                Fail(null, "the script does not load: " + e.Message, e.ToString());
                return 1;
            }

            long rows = 0;
            try
            {
                if (job.Kind == "task") RunTask(asm);
                else rows = RunComponent(job, asm, stdin);
            }
            catch (Exception e)
            {
                var (msg, trace) = ScriptErrors.Describe(e);
                long? row = Host.Phase == "ProcessInput" ? Host.CurrentRow : (long?)null;
                if (Host.Phase.Length > 0 && Host.Phase != "ProcessInput") msg = "in " + Host.Phase + ": " + msg;
                Fail(row, msg, trace);
                return 1;
            }
            if (Host.Errors.Count > 0)
            {
                Fail(null, "the script reported " + (Host.Errors.Count == 1 ? "an error" : Host.Errors.Count + " errors") + ": " + Host.Errors[0], "");
                return 1;
            }
            var changed = Host.Vars.Where(kv => !initial.TryGetValue(kv.Key, out var old) || !Equals(old, kv.Value)).ToList();
            if (changed.Count > 0)
                Host.Emit(w =>
                {
                    w.WriteStartObject("vars");
                    foreach (var kv in changed)
                    {
                        w.WritePropertyName(kv.Key);
                        Values.Write(w, kv.Value);
                    }
                    w.WriteEndObject();
                });
            Host.Emit(w => w.WriteNumber("done", rows));
            return 0;
        }

        static Type FindScriptMain(Assembly asm, Type baseType)
        {
            var types = asm.GetTypes().Where(t => t.IsClass && !t.IsAbstract && baseType.IsAssignableFrom(t)).ToList();
            return types.FirstOrDefault(t => t.GetCustomAttributes(false).Any(a => a.GetType().Name.StartsWith("SSISScript", StringComparison.Ordinal)))
                ?? types.FirstOrDefault(t => t.Name == "ScriptMain")
                ?? types.FirstOrDefault();
        }

        static void RunTask(Assembly asm)
        {
            var baseType = typeof(Microsoft.SqlServer.Dts.Tasks.ScriptTask.VSTARTScriptObjectModelBase);
            var t = FindScriptMain(asm, baseType)
                ?? throw new InvalidOperationException("no ScriptMain class (derived from VSTARTScriptObjectModelBase) found");
            Host.Phase = "Main";
            var obj = (Microsoft.SqlServer.Dts.Tasks.ScriptTask.VSTARTScriptObjectModelBase)Activator.CreateInstance(t);
            var main = t.GetMethod("Main", BindingFlags.Public | BindingFlags.NonPublic | BindingFlags.Instance, null, Type.EmptyTypes, null)
                ?? throw new InvalidOperationException("ScriptMain has no Main() method");
            main.Invoke(obj, BindingFlags.DoNotWrapExceptions, null, null, null);
            Host.Phase = "";
            int result = obj.Dts.TaskResult;
            Host.Emit(w => w.WriteNumber("result", result));
            if (result == (int)Microsoft.SqlServer.Dts.Runtime.DTSExecResult.Failure)
                throw new TaskFailedException(Host.Errors.Count > 0
                    ? "the script task failed: " + Host.Errors[0]
                    : "the script task set its result to Failure");
        }

        sealed class TaskFailedException : Exception
        {
            public TaskFailedException(string m) : base(m) { }
        }

        static long RunComponent(Job job, Assembly asm, StreamReader stdin)
        {
            var t = FindScriptMain(asm, typeof(Microsoft.SqlServer.Dts.Pipeline.ScriptComponent))
                ?? throw new InvalidOperationException("no ScriptMain class (derived from UserComponent) found");
            Host.Phase = "constructor";
            var obj = Activator.CreateInstance(t);
            Host.Phase = "";

            long read = job.RowOffset;
            BufferState input = null;
            var outputs = new List<BufferState>();
            if (job.Input != null)
            {
                var cols = job.InputBufferColumns();
                int nIn = job.Input.Columns.Length;
                var sync = job.SyncOutput;
                int[] emit = sync == null ? null : sync.Columns.Select(c =>
                    Array.FindIndex(cols, x => string.Equals(x.Name, c.Name, StringComparison.OrdinalIgnoreCase))).ToArray();
                Func<object[]> next = () =>
                {
                    while (true)
                    {
                        string line = stdin.ReadLine();
                        if (line == null) return null;
                        if (line.Length == 0) continue;
                        if (line[0] == '{')
                        {
                            Sync(line, outputs);
                            continue;
                        }
                        read++;
                        using var d = JsonDocument.Parse(line);
                        var vals = new object[cols.Length];
                        int i = 0;
                        foreach (var v in d.RootElement.EnumerateArray())
                        {
                            if (i >= nIn) break;
                            try { vals[i] = Values.FromJson(v, cols[i].Type); }
                            catch (Exception e) when (e is FormatException || e is OverflowException || e is InvalidCastException)
                            {
                                throw new FormatException($"column {cols[i].Name}: {v.GetRawText()} is not a valid {cols[i].Type} ({e.Message})");
                            }
                            i++;
                        }
                        return vals;
                    }
                };
                input = new BufferState(cols, next, emit, null, sync != null, job.RowOffset);
            }
            bool first = true;
            foreach (var o in job.Outputs)
            {
                if (o.Synchronous) { first = false; continue; }
                outputs.Add(new BufferState(o.Columns, null, Enumerable.Range(0, o.Columns.Length).ToArray(), first ? null : o.Name, false));
                first = false;
            }
            var exec = t.GetMethod("D365Execute") ?? throw new InvalidOperationException("ScriptMain does not derive from UserComponent");
            exec.Invoke(obj, BindingFlags.DoNotWrapExceptions, null, new object[] { input, outputs.ToArray() }, null);
            foreach (var o in outputs) o.Finish();
            Host.Phase = "";
            if (Host.Skipped > 0) Host.Log(Host.Skipped + " row(s) skipped after errors");
            return read;
        }

        /// <summary>A {"sync": n} line. The rows before it are processed (the input buffer
        /// wrote each one when it moved on), so write the rows the outputs still hold and say so.</summary>
        static void Sync(string line, List<BufferState> outputs)
        {
            using var d = JsonDocument.Parse(line);
            if (d.RootElement.ValueKind != JsonValueKind.Object || !d.RootElement.TryGetProperty("sync", out var n)) return;
            foreach (var o in outputs) o.Finish();
            string raw = n.GetRawText();
            Host.Emit(w =>
            {
                w.WritePropertyName("synced");
                w.WriteRawValue(raw);
            });
            Host.Flush();
        }
    }
}
