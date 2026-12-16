using System;
using System.Collections.Generic;
using System.Collections.Immutable;
using System.Diagnostics;
using System.IO;
using System.Linq;
using System.Reflection;
using System.Text;
using System.Text.RegularExpressions;
using D365Compat;
using Microsoft.CodeAnalysis;
using Microsoft.CodeAnalysis.Emit;
using Microsoft.CodeAnalysis.Operations;
using Microsoft.CodeAnalysis.Text;
using CS = Microsoft.CodeAnalysis.CSharp;
using VB = Microsoft.CodeAnalysis.VisualBasic;

namespace D365ScriptHost
{
    internal sealed class SourceFile
    {
        public string Name;
        public string Code;
        public int LineOffset;
    }

    internal sealed class Port
    {
        public string Name;
        public Column[] Columns;
        public bool Synchronous;
    }

    internal sealed class Diag
    {
        public string File;
        public int Line;
        public int Column;
        public int EndLine;
        public int EndColumn;
        public string Id;
        public string Severity;
        public string Message;

        public override string ToString() =>
            (File != null ? File + " line " + Line + ", column " + Column + ": " : "") + Id + " " + Message;
    }

    internal sealed class Compiled
    {
        public List<Diag> Diagnostics = new List<Diag>();
        public bool Ok;
        public byte[] Wrapper;
        public byte[] Script;
    }

    internal static class Compiler
    {
        static readonly string[] CsUsings =
        {
            "System", "System.Data", "System.IO", "System.Linq", "System.Text", "System.Collections.Generic",
            "System.Globalization", "System.Text.RegularExpressions",
        };

        static readonly string[] VbImports =
        {
            "Microsoft.VisualBasic", "System", "System.Collections", "System.Collections.Generic", "System.Data",
            "System.Diagnostics", "System.Linq", "System.IO", "System.Text", "System.Globalization",
        };

        static List<MetadataReference> _refs;

        static List<MetadataReference> References()
        {
            if (_refs != null) return _refs;
            string fx = Path.GetDirectoryName(typeof(object).Assembly.Location);
            var tpa = ((AppContext.GetData("TRUSTED_PLATFORM_ASSEMBLIES") as string) ?? "")
                .Split(Path.PathSeparator, StringSplitOptions.RemoveEmptyEntries);
            var refs = new List<MetadataReference>();
            foreach (var p in tpa)
            {
                if (!string.Equals(Path.GetDirectoryName(p), fx, StringComparison.OrdinalIgnoreCase)) continue;
                string n = Path.GetFileName(p);
                if (!n.EndsWith(".dll", StringComparison.OrdinalIgnoreCase)) continue;
                if (n.StartsWith("Microsoft.CodeAnalysis", StringComparison.OrdinalIgnoreCase)) continue;
                try { refs.Add(MetadataReference.CreateFromFile(p)); } catch (Exception) { }
            }
            refs.Add(MetadataReference.CreateFromFile(typeof(Compiler).Assembly.Location));
            _refs = refs;
            return refs;
        }

        public static string Ident(string name)
        {
            var sb = new StringBuilder();
            foreach (char c in name ?? "")
                if (char.IsLetterOrDigit(c)) sb.Append(c);
            if (sb.Length == 0 || char.IsDigit(sb[0])) sb.Insert(0, '_');
            return sb.ToString();
        }

        static string CsName(string ident) =>
            CS.SyntaxFacts.GetKeywordKind(ident) != CS.SyntaxKind.None ? "@" + ident : ident;

        /// <summary>Property names for columns: SSIS keeps letters and digits only.</summary>
        public static void NameColumns(IEnumerable<Column> cols)
        {
            var taken = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var c in cols)
            {
                string p = Ident(c.Name);
                string baseName = p;
                for (int i = 2; !taken.Add(p); i++) p = baseName + i;
                c.Property = p;
            }
        }

        // Code generated for a Script Component: typed buffers, UserComponent, Variables, Connections.
        public static string Wrapper(Job job)
        {
            var sb = new StringBuilder();
            sb.AppendLine("using System;");
            sb.AppendLine("using Microsoft.SqlServer.Dts.Pipeline;");
            sb.AppendLine("using Microsoft.SqlServer.Dts.Pipeline.Wrapper;");
            sb.AppendLine("using Microsoft.SqlServer.Dts.Runtime.Wrapper;");
            string inName = job.Input != null ? Ident(job.Input.Name) : null;
            if (job.Input != null) Buffer(sb, inName + "Buffer", job.InputBufferColumns());
            foreach (var o in job.AsyncOutputs()) Buffer(sb, Ident(o.Name) + "Buffer", o.Columns);

            sb.AppendLine("public class UserComponent : ScriptComponent {");
            sb.AppendLine("  public Connections Connections;");
            sb.AppendLine("  public Variables Variables;");
            foreach (var o in job.AsyncOutputs())
                sb.AppendLine($"  public {Ident(o.Name)}Buffer {Ident(o.Name)}Buffer;");
            sb.AppendLine("  public UserComponent() { Connections = new Connections(this); Variables = new Variables(this); }");
            if (job.Input != null)
            {
                sb.AppendLine($"  public virtual void {inName}_ProcessInput({inName}Buffer Buffer) {{");
                sb.AppendLine($"    while (Buffer.NextRow()) D365Compat.Host.ProcessRow(() => {inName}_ProcessInputRow(Buffer), Buffer);");
                sb.AppendLine("  }");
                sb.AppendLine($"  public virtual void {inName}_ProcessInputRow({inName}Buffer Row) {{ }}");
            }
            sb.AppendLine("  public virtual void CreateNewOutputRows() { }");
            sb.AppendLine("  public void D365Execute(D365Compat.BufferState input, D365Compat.BufferState[] outputs) {");
            int k = 0;
            foreach (var o in job.AsyncOutputs())
                sb.AppendLine($"    {Ident(o.Name)}Buffer = new {Ident(o.Name)}Buffer(outputs[{k++}]);");
            sb.AppendLine("    D365Compat.Host.Phase = \"AcquireConnections\"; AcquireConnections(null);");
            sb.AppendLine("    D365Compat.Host.Phase = \"PreExecute\"; PreExecute();");
            sb.AppendLine("    if (!D365Compat.Host.Resumed) { D365Compat.Host.Phase = \"CreateNewOutputRows\"; CreateNewOutputRows(); }");
            if (job.Input != null)
                sb.AppendLine($"    D365Compat.Host.Phase = \"ProcessInput\"; {inName}_ProcessInput(new {inName}Buffer(input));");
            sb.AppendLine("    D365Compat.Host.Phase = \"PostExecute\"; PostExecute();");
            sb.AppendLine("    D365Compat.Host.Phase = \"ReleaseConnections\"; ReleaseConnections();");
            sb.AppendLine("  }");
            sb.AppendLine("}");

            sb.AppendLine("public class Connections {");
            sb.AppendLine("  ScriptComponent ParentComponent;");
            sb.AppendLine("  public Connections(ScriptComponent Component) { ParentComponent = Component; }");
            var used = new HashSet<string>(StringComparer.OrdinalIgnoreCase);
            foreach (var name in job.Connections.Keys)
            {
                string id = Ident(name);
                if (!used.Add(id)) continue;
                sb.AppendLine($"  public IDTSConnectionManager100 {CsName(id)} {{ get {{ return new ConnectionWrapper({Lit(name)}); }} }}");
            }
            sb.AppendLine("}");

            sb.AppendLine("public class Variables {");
            sb.AppendLine("  ScriptComponent ParentComponent;");
            sb.AppendLine("  public Variables(ScriptComponent Component) { ParentComponent = Component; }");
            used.Clear();
            foreach (var kv in Host.VarTypes)
            {
                string id = Ident(kv.Key);
                if (!used.Add(id)) continue;
                string t = Values.ClrName(kv.Value);
                sb.AppendLine($"  public {t} {CsName(id)} {{ get {{ return D365Compat.Host.GetVar<{t}>({Lit(kv.Key)}); }} set {{ D365Compat.Host.SetVar({Lit(kv.Key)}, value); }} }}");
            }
            sb.AppendLine("}");
            return sb.ToString();
        }

        static void Buffer(StringBuilder sb, string cls, Column[] cols)
        {
            sb.AppendLine($"public class {cls} : ScriptBuffer {{");
            sb.AppendLine($"  public {cls}(D365Compat.BufferState state) : base(state) {{ }}");
            for (int i = 0; i < cols.Length; i++)
            {
                var c = cols[i];
                string t = Values.ClrName(c.Type);
                string p = CsName(c.Property);
                sb.AppendLine($"  public {t} {p} {{ get {{ return D365Get<{t}>({i}); }} set {{ D365Set({i}, value); }} }}");
                sb.AppendLine($"  public bool {c.Property}_IsNull {{ get {{ return IsNull({i}); }} set {{ if (value) SetNull({i}); }} }}");
            }
            sb.AppendLine("}");
        }

        static string Lit(string s) => CS.SymbolDisplay.FormatLiteral(s ?? "", true);

        // Snippets without a ScriptMain class are wrapped in one (line numbers are kept).
        static void WrapSnippet(Job job, SourceFile f)
        {
            bool vb = job.Language == "vb";
            var hasClass = new Regex(vb ? @"(?im)^\s*(partial\s+)?(public\s+)?(partial\s+)?class\s+ScriptMain\b" : @"\bclass\s+ScriptMain\b");
            if (hasClass.IsMatch(f.Code)) return;
            bool task = job.Kind == "task";
            var head = new StringBuilder();
            string tail;
            if (vb)
            {
                if (task) head.AppendLine("Imports Microsoft.SqlServer.Dts.Runtime");
                else head.AppendLine("Imports Microsoft.SqlServer.Dts.Pipeline.Wrapper");
                head.AppendLine("Public Class ScriptMain");
                head.AppendLine(task ? "Inherits Microsoft.SqlServer.Dts.Tasks.ScriptTask.VSTARTScriptObjectModelBase" : "Inherits UserComponent");
                tail = (task && !Regex.IsMatch(f.Code, @"(?i)\bEnum\s+ScriptResults\b")
                    ? "\nEnum ScriptResults\nSuccess = 0\nFailure = 1\nEnd Enum" : "") + "\nEnd Class\n";
            }
            else
            {
                foreach (var u in CsUsings) head.Append("using ").Append(u).Append("; ");
                head.AppendLine(task ? "using Microsoft.SqlServer.Dts.Runtime;" : "using Microsoft.SqlServer.Dts.Pipeline.Wrapper;");
                head.AppendLine(task
                    ? "public partial class ScriptMain : Microsoft.SqlServer.Dts.Tasks.ScriptTask.VSTARTScriptObjectModelBase {"
                    : "public class ScriptMain : UserComponent {");
                tail = (task && !Regex.IsMatch(f.Code, @"\benum\s+ScriptResults\b")
                    ? "\nenum ScriptResults { Success = 0, Failure = 1 }" : "") + "\n}\n";
            }
            string h = head.ToString();
            f.LineOffset = h.Count(c => c == '\n');
            f.Code = h + f.Code + tail;
        }

        public static Compiled Compile(Job job, bool forRun)
        {
            var result = new Compiled();
            foreach (var f in job.Files) WrapSnippet(job, f);
            ScriptErrorsMap.Files.Clear();
            foreach (var f in job.Files) ScriptErrorsMap.Files[f.Name] = f.LineOffset;

            var refs = new List<MetadataReference>(References());
            if (job.Kind == "component")
            {
                string src = Wrapper(job);
                var tree = CS.CSharpSyntaxTree.ParseText(src, new CS.CSharpParseOptions(CS.LanguageVersion.Latest), "D365Wrapper.cs", Encoding.UTF8);
                var comp = CS.CSharpCompilation.Create("D365ScriptWrapper", new[] { tree }, refs,
                    new CS.CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary));
                using var ms = new MemoryStream();
                var er = comp.Emit(ms);
                if (!er.Success)
                {
                    foreach (var d in er.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error))
                        result.Diagnostics.Add(ToDiag(d, job));
                    result.Diagnostics.Add(new Diag
                    {
                        Id = "D365W", Severity = "error",
                        Message = "the generated column/variable classes do not compile; check the column and variable names",
                    });
                    return result;
                }
                result.Wrapper = ms.ToArray();
                refs.Add(MetadataReference.CreateFromImage(result.Wrapper));
            }

            foreach (var f in job.Files) f.Code = RewriteLiterals(job, f.Code, f.Name);
            var compilation = Create(job, refs, job.Files.Select(f => f.Code).ToList());
            var diags = compilation.GetDiagnostics()
                .Where(d => d.Severity >= DiagnosticSeverity.Warning && !d.IsSuppressed)
                .Where(d => d.Id != "CS1701" && d.Id != "CS1702" && d.Id != "BC40056" && d.Id != "BC42025")
                .ToList();
            result.Diagnostics.AddRange(diags.Select(d => ToDiag(d, job)));
            result.Ok = !diags.Any(d => d.Severity == DiagnosticSeverity.Error);
            if (!result.Ok || !forRun) return result;

            var rewritten = new List<string>();
            foreach (var t in compilation.SyntaxTrees)
                rewritten.Add(WrapIoArguments(compilation, t, job.Language == "vb"));
            var final = Create(job, refs, rewritten);
            using (var pe = new MemoryStream())
            {
                var er = final.Emit(pe, options: new EmitOptions(debugInformationFormat: DebugInformationFormat.Embedded));
                if (!er.Success)
                {
                    // Path mapping made the code invalid: fall back to the code as written.
                    pe.SetLength(0);
                    er = compilation.Emit(pe, options: new EmitOptions(debugInformationFormat: DebugInformationFormat.Embedded));
                    if (!er.Success)
                    {
                        result.Ok = false;
                        result.Diagnostics.AddRange(er.Diagnostics.Where(d => d.Severity == DiagnosticSeverity.Error).Select(d => ToDiag(d, job)));
                        return result;
                    }
                }
                result.Script = pe.ToArray();
            }
            return result;
        }

        static Compilation Create(Job job, List<MetadataReference> refs, List<string> sources)
        {
            if (job.Language == "vb")
            {
                var po = new VB.VisualBasicParseOptions(VB.LanguageVersion.Latest);
                var trees = sources.Select((s, i) => VB.VisualBasicSyntaxTree.ParseText(SourceText.From(s, Encoding.UTF8), po, job.Files[i].Name)).ToList();
                var opts = new VB.VisualBasicCompilationOptions(OutputKind.DynamicallyLinkedLibrary,
                        globalImports: VbImports.Select(VB.GlobalImport.Parse),
                        optionStrict: VB.OptionStrict.Off, optionInfer: true, optionExplicit: true,
                        rootNamespace: "", optimizationLevel: OptimizationLevel.Debug);
                return VB.VisualBasicCompilation.Create("D365Script", trees, refs, opts);
            }
            var cpo = new CS.CSharpParseOptions(CS.LanguageVersion.Latest);
            var ctrees = sources.Select((s, i) => CS.CSharpSyntaxTree.ParseText(SourceText.From(s, Encoding.UTF8), cpo, job.Files[i].Name)).ToList();
            var copts = new CS.CSharpCompilationOptions(OutputKind.DynamicallyLinkedLibrary,
                optimizationLevel: OptimizationLevel.Debug, allowUnsafe: true,
                nullableContextOptions: NullableContextOptions.Disable);
            return CS.CSharpCompilation.Create("D365Script", ctrees, refs, copts);
        }

        static Diag ToDiag(Diagnostic d, Job job)
        {
            var diag = new Diag
            {
                Id = d.Id,
                Severity = d.Severity == DiagnosticSeverity.Error ? "error" : "warning",
                Message = d.GetMessage(System.Globalization.CultureInfo.InvariantCulture),
            };
            if (d.Location.IsInSource)
            {
                var span = d.Location.GetLineSpan();
                diag.File = span.Path;
                int off = ScriptErrorsMap.Files.TryGetValue(span.Path ?? "", out var o) ? o : 0;
                diag.Line = Math.Max(1, span.StartLinePosition.Line + 1 - off);
                diag.Column = span.StartLinePosition.Character + 1;
                diag.EndLine = Math.Max(1, span.EndLinePosition.Line + 1 - off);
                diag.EndColumn = span.EndLinePosition.Character + 1;
            }
            return diag;
        }

        // String literals that start with a mapped Windows folder get the local folder instead.
        static string RewriteLiterals(Job job, string code, string name)
        {
            if (Paths.Map_.Count == 0) return code;
            bool vb = job.Language == "vb";
            SyntaxTree tree = vb
                ? VB.VisualBasicSyntaxTree.ParseText(code, path: name)
                : CS.CSharpSyntaxTree.ParseText(code, path: name);
            var edits = new List<(int start, int len, string text)>();
            foreach (var tok in tree.GetRoot().DescendantTokens())
            {
                bool isLit = vb
                    ? tok.RawKind == (int)VB.SyntaxKind.StringLiteralToken
                    : tok.RawKind == (int)CS.SyntaxKind.StringLiteralToken;
                if (!isLit) continue;
                string value = tok.ValueText;
                string mapped = Paths.MapPrefixOnly(value);
                if (mapped == null || mapped.IndexOf('\n') >= 0) continue;
                string text = vb
                    ? "\"" + mapped.Replace("\"", "\"\"") + "\""
                    : CS.SymbolDisplay.FormatLiteral(mapped, true);
                edits.Add((tok.Span.Start, tok.Span.Length, text));
            }
            if (edits.Count == 0) return code;
            var sb = new StringBuilder(code);
            foreach (var e in edits.OrderByDescending(e => e.start))
            {
                sb.Remove(e.start, e.len);
                sb.Insert(e.start, e.text);
            }
            return sb.ToString();
        }

        // Path arguments of System.IO calls (File, Directory, StreamWriter, ...) go through Paths.Map.
        static string WrapIoArguments(Compilation comp, SyntaxTree tree, bool vb)
        {
            string code = tree.GetText().ToString();
            if (Paths.Map_.Count == 0 && Environment.OSVersion.Platform == PlatformID.Win32NT) return code;
            var model = comp.GetSemanticModel(tree);
            var inserts = new List<(int pos, int order, string text)>();
            var seen = new HashSet<TextSpan>();
            foreach (var node in tree.GetRoot().DescendantNodes())
            {
                IOperation op;
                try { op = model.GetOperation(node); }
                catch (Exception) { continue; }
                IMethodSymbol m;
                ImmutableArray<IArgumentOperation> args;
                if (op is IInvocationOperation inv) { m = inv.TargetMethod; args = inv.Arguments; }
                else if (op is IObjectCreationOperation oc) { m = oc.Constructor; args = oc.Arguments; }
                else continue;
                if (m?.ContainingType?.ContainingNamespace?.ToDisplayString() != "System.IO") continue;
                foreach (var a in args)
                {
                    if (a.IsImplicit || a.ArgumentKind != ArgumentKind.Explicit || a.Parameter == null) continue;
                    if (a.Parameter.Type.SpecialType != SpecialType.System_String) continue;
                    string pn = a.Parameter.Name.ToLowerInvariant();
                    if (!(pn.Contains("path") || pn.Contains("file") || pn.Contains("dir"))) continue;
                    var syn = a.Value.Syntax;
                    if (syn == null || syn.SyntaxTree != tree || !seen.Add(syn.Span)) continue;
                    inserts.Add((syn.Span.Start, 1, vb ? "Global.D365Compat.Paths.Map(" : "global::D365Compat.Paths.Map("));
                    inserts.Add((syn.Span.End, 0, ")"));
                }
            }
            if (inserts.Count == 0) return code;
            var sb = new StringBuilder(code);
            foreach (var i in inserts.OrderByDescending(i => i.pos).ThenBy(i => i.order))
                sb.Insert(i.pos, i.text);
            return sb.ToString();
        }

        public static Assembly Load(Compiled c, out System.Runtime.Loader.AssemblyLoadContext alc)
        {
            var ctx = new ScriptLoadContext();
            if (c.Wrapper != null) ctx.Wrapper = ctx.LoadFromStream(new MemoryStream(c.Wrapper));
            alc = ctx;
            return ctx.LoadFromStream(new MemoryStream(c.Script));
        }

        sealed class ScriptLoadContext : System.Runtime.Loader.AssemblyLoadContext
        {
            public Assembly Wrapper;

            public ScriptLoadContext() : base("d365-script", isCollectible: false) { }

            protected override Assembly Load(AssemblyName name)
            {
                if (Wrapper != null && name.Name == Wrapper.GetName().Name) return Wrapper;
                if (name.Name == typeof(Compiler).Assembly.GetName().Name) return typeof(Compiler).Assembly;
                return null;
            }
        }
    }

    /// <summary>User files and their line offsets (for diagnostics and runtime errors).</summary>
    internal static class ScriptErrorsMap
    {
        public static readonly Dictionary<string, int> Files = new Dictionary<string, int>(StringComparer.OrdinalIgnoreCase);
    }
}

namespace D365Compat
{
    internal static class ScriptErrors
    {
        public static (string message, string trace) Describe(Exception e)
        {
            while ((e is System.Reflection.TargetInvocationException || e is AggregateException) && e.InnerException != null)
                e = e.InnerException;
            var st = new StackTrace(e, true);
            var lines = new List<string>();
            string where = null;
            foreach (var frame in st.GetFrames() ?? Array.Empty<StackFrame>())
            {
                string file = frame.GetFileName();
                if (file == null) continue;
                string name = Path.GetFileName(file);
                if (!D365ScriptHost.ScriptErrorsMap.Files.TryGetValue(name, out int off)) continue;
                int line = frame.GetFileLineNumber() - off;
                var method = frame.GetMethod();
                string m = method == null ? "?" : (method.DeclaringType?.Name + "." + method.Name);
                lines.Add($"  at {m} in {name}:line {line}");
                if (where == null) where = $"{name} line {line} ({m})";
            }
            string msg = e.GetType().Name + ": " + e.Message;
            if (where != null) msg = where + ": " + msg;
            return (msg, string.Join("\n", lines));
        }
    }
}
