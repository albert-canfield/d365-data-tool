// The parts of the SSIS script object model that scripts use, implemented over the host's
// runtime state. Names and signatures follow the SSIS assemblies so code compiles unchanged.
using System;
using System.Collections;
using System.Collections.Generic;
using System.Linq;
using D365Compat;

namespace Microsoft.SqlServer.Dts.Runtime
{
    public enum DTSExecResult { Success = 0, Failure = 1, Completion = 2, Canceled = 3 }

    public enum DTSLogEntryFrequency { Occasional = 0, Consistent = 1, Proportional = 2 }

    public class Variable
    {
        readonly string _name;

        internal Variable(string name) { _name = name; }

        public string Name
        {
            get
            {
                int i = _name.LastIndexOf("::", StringComparison.Ordinal);
                return i >= 0 ? _name.Substring(i + 2) : _name;
            }
        }

        public string Namespace
        {
            get
            {
                int i = _name.LastIndexOf("::", StringComparison.Ordinal);
                return i >= 0 ? _name.Substring(0, i) : "User";
            }
        }

        public string QualifiedName => Namespace + "::" + Name;

        public object Value
        {
            get => Host.GetVar(_name);
            set => Host.SetVar(_name, value);
        }

        public TypeCode DataType => Value == null ? TypeCode.Empty : Type.GetTypeCode(Value.GetType());

        public bool ReadOnly => false;

        public override string ToString() => Convert.ToString(Value, System.Globalization.CultureInfo.InvariantCulture);
    }

    public class Variables : IEnumerable<Variable>
    {
        public Variable this[object index]
        {
            get
            {
                string name = index is int i ? Host.Vars.Keys.ElementAt(i) : Convert.ToString(index);
                if (!Host.HasVar(name))
                    throw new KeyNotFoundException("The variable '" + name + "' is not a job var.");
                return new Variable(name);
            }
        }

        public int Count => Host.Vars.Count;

        public bool Contains(object index) => Host.HasVar(Convert.ToString(index));

        public bool Locked => false;

        public void Unlock() { }

        public IEnumerator<Variable> GetEnumerator() =>
            Host.Vars.Keys.ToList().Select(k => new Variable(k)).GetEnumerator();

        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
    }

    public class VariableDispenser
    {
        public void LockForRead(string variable) { }
        public void LockForWrite(string variable) { }
        public void GetVariables(ref Variables variables) { variables = new Variables(); }
        public void LockOneForRead(string variable, ref Variables variables) { variables = new Variables(); }
        public void LockOneForWrite(string variable, ref Variables variables) { variables = new Variables(); }
        public bool Contains(string variable) => Host.HasVar(variable);
    }

    public class ConnectionManager
    {
        internal ConnectionManager(string name) { Name = name; }

        public string Name { get; }

        public string ConnectionString
        {
            get => Host.Connection(Name);
            set => Host.Connections_[Name] = value;
        }

        public object AcquireConnection(object txn) => ConnectionString;

        public void ReleaseConnection(object connection) { }
    }

    public class Connections : IEnumerable<ConnectionManager>
    {
        public ConnectionManager this[object index]
        {
            get
            {
                string name = index is int i ? Host.ConnectionNames.ElementAt(i) : Convert.ToString(index);
                return new ConnectionManager(name);
            }
        }

        public int Count => Host.ConnectionNames.Count();

        public bool Contains(object index) => Host.ConnectionNames.Contains(Convert.ToString(index), StringComparer.OrdinalIgnoreCase);

        public IEnumerator<ConnectionManager> GetEnumerator() =>
            Host.ConnectionNames.ToList().Select(n => new ConnectionManager(n)).GetEnumerator();

        IEnumerator IEnumerable.GetEnumerator() => GetEnumerator();
    }

    public interface IDTSComponentEvents
    {
        void FireError(int errorCode, string subComponent, string description, string helpFile, int helpContext);
        void FireWarning(int warningCode, string subComponent, string description, string helpFile, int helpContext);
        void FireInformation(int informationCode, string subComponent, string description, string helpFile, int helpContext, ref bool fireAgain);
        void FireProgress(string progressDescription, int percentComplete, int progressCountLow, int progressCountHigh, string subComponent, ref bool fireAgain);
        bool FireQueryCancel();
        void FireCustomEvent(string eventName, string eventText, ref object[] arguments, string subComponent, ref bool fireAgain);
    }

    internal sealed class TaskEvents : IDTSComponentEvents
    {
        public void FireError(int errorCode, string subComponent, string description, string helpFile, int helpContext) =>
            Host.FireError(subComponent, description);

        public void FireWarning(int warningCode, string subComponent, string description, string helpFile, int helpContext) =>
            Host.FireWarning(subComponent, description);

        public void FireInformation(int informationCode, string subComponent, string description, string helpFile, int helpContext, ref bool fireAgain) =>
            Host.FireInformation(subComponent, description);

        public void FireProgress(string progressDescription, int percentComplete, int progressCountLow, int progressCountHigh, string subComponent, ref bool fireAgain) =>
            Host.FireInformation(subComponent, progressDescription + " (" + percentComplete + "%)");

        public bool FireQueryCancel() => false;

        public void FireCustomEvent(string eventName, string eventText, ref object[] arguments, string subComponent, ref bool fireAgain) =>
            Host.FireInformation(subComponent, eventName + ": " + eventText);
    }
}

namespace Microsoft.SqlServer.Dts.Runtime.Wrapper
{
    public interface IDTSConnectionManager100
    {
        string Name { get; }
        string ConnectionString { get; set; }
        object AcquireConnection(object pTransaction);
        void ReleaseConnection(object pConnection);
    }

    public interface IDTSVariables100 { }

    public sealed class ConnectionWrapper : IDTSConnectionManager100
    {
        public ConnectionWrapper(string name) { Name = name; }
        public string Name { get; }
        public string ConnectionString { get => Host.Connection(Name); set => Host.Connections_[Name] = value; }
        public object AcquireConnection(object pTransaction) => ConnectionString;
        public void ReleaseConnection(object pConnection) { }
    }
}

namespace Microsoft.SqlServer.Dts.Pipeline.Wrapper
{
    public interface IDTSComponentMetaData100
    {
        string Name { get; }
        void FireError(int ErrorCode, string SubComponent, string Description, string HelpFile, int HelpContext, out bool pbCancel);
        void FireWarning(int WarningCode, string SubComponent, string Description, string HelpFile, int HelpContext);
        void FireInformation(int InformationCode, string SubComponent, string Description, string HelpFile, int HelpContext, ref bool pbFireAgain);
        void FireProgress(string ProgressDescription, int PercentComplete, int ProgressCountLow, int ProgressCountHigh, string SubComponent, ref bool pbFireAgain);
        void FireCustomEvent(string EventName, string EventText, ref object[] ArgumentsArray, string SubComponent, ref bool pbFireAgain);
        void IncrementPipelinePerfCounter(uint DataCode, uint DiffValue);
    }

    public interface IDTSInput100 { }
    public interface IDTSOutput100 { }

    internal sealed class ComponentMetaData : IDTSComponentMetaData100
    {
        public string Name => "Script Component";

        public void FireError(int ErrorCode, string SubComponent, string Description, string HelpFile, int HelpContext, out bool pbCancel)
        {
            pbCancel = false;
            Host.FireError(SubComponent, Description);
        }

        public void FireWarning(int WarningCode, string SubComponent, string Description, string HelpFile, int HelpContext) =>
            Host.FireWarning(SubComponent, Description);

        public void FireInformation(int InformationCode, string SubComponent, string Description, string HelpFile, int HelpContext, ref bool pbFireAgain) =>
            Host.FireInformation(SubComponent, Description);

        public void FireProgress(string ProgressDescription, int PercentComplete, int ProgressCountLow, int ProgressCountHigh, string SubComponent, ref bool pbFireAgain) =>
            Host.FireInformation(SubComponent, ProgressDescription + " (" + PercentComplete + "%)");

        public void FireCustomEvent(string EventName, string EventText, ref object[] ArgumentsArray, string SubComponent, ref bool pbFireAgain) =>
            Host.FireInformation(SubComponent, EventName + ": " + EventText);

        public void IncrementPipelinePerfCounter(uint DataCode, uint DiffValue) { }
    }
}

namespace Microsoft.SqlServer.Dts.Pipeline
{
    using Microsoft.SqlServer.Dts.Pipeline.Wrapper;
    using Microsoft.SqlServer.Dts.Runtime.Wrapper;

    [AttributeUsage(AttributeTargets.Class)]
    public sealed class SSISScriptComponentEntryPointAttribute : Attribute { }

    /// <summary>Thrown when a script reads a column whose value is null (as SSIS does).</summary>
    public class ColumnIsNullException : Exception
    {
        public ColumnIsNullException(string column)
            : base("The value of column '" + column + "' is null; check " + column + "_IsNull first.") { }
    }

    public class PipelineBuffer { }

    public class OutputNameMap { }

    /// <summary>Base of the generated Input0Buffer / Output0Buffer classes.</summary>
    public class ScriptBuffer
    {
        readonly BufferState _state;

        protected ScriptBuffer(BufferState state) { _state = state; }

        public BufferState D365State => _state;

        public bool NextRow() => _state.NextRow();

        public void AddRow() => _state.AddRow();

        public bool EndOfRowset() => _state.EndOfRowset();

        public void SetEndOfRowset() => _state.SetEndOfRowset();

        protected bool IsNull(int columnIndex) => _state.IsNull(columnIndex);

        protected void SetNull(int columnIndex) => _state.SetNull(columnIndex);

        protected T D365Get<T>(int columnIndex) => _state.Get<T>(columnIndex);

        protected void D365Set(int columnIndex, object value) => _state.Set(columnIndex, value);
    }

    public class ScriptComponent
    {
        public ScriptComponent() { }

        public IDTSComponentMetaData100 ComponentMetaData { get; } = new ComponentMetaData();

        public virtual void AcquireConnections(object Transaction) { }
        public virtual void ReleaseConnections() { }
        public virtual void PreExecute() { }
        public virtual void PostExecute() { }
        public virtual void FinishOutputs() { }

        public void Log(string message, int dataCode, byte[] dataBytes) => Host.Log(message);

        public Microsoft.SqlServer.Dts.Runtime.VariableDispenser VariableDispenser { get; } = new Microsoft.SqlServer.Dts.Runtime.VariableDispenser();

        protected IDTSConnectionManager100 D365Connection(string name) => new ConnectionWrapper(name);
    }
}

namespace Microsoft.SqlServer.Dts.Tasks.ScriptTask
{
    using Microsoft.SqlServer.Dts.Runtime;

    [AttributeUsage(AttributeTargets.Class)]
    public sealed class SSISScriptTaskEntryPointAttribute : Attribute { }

    public class ScriptObjectModel
    {
        public Variables Variables { get; } = new Variables();
        public Connections Connections { get; } = new Connections();
        public IDTSComponentEvents Events { get; } = new TaskEvents();
        public VariableDispenser VariableDispenser { get; } = new VariableDispenser();
        public int TaskResult { get; set; } = (int)DTSExecResult.Success;
        public object ExecutionValue { get; set; }
        public object Transaction => null;

        public void Log(string messageText, int dataCode, byte[] dataBytes) => Host.Log(messageText);
    }

    public class VSTARTScriptObjectModelBase
    {
        public ScriptObjectModel Dts { get; } = new ScriptObjectModel();
    }
}

namespace System.AddIn
{
    [AttributeUsage(AttributeTargets.Class)]
    public sealed class AddInAttribute : Attribute
    {
        public AddInAttribute(string name) { Name = name; }
        public string Name { get; }
        public string Version { get; set; }
        public string Publisher { get; set; }
        public string Description { get; set; }
    }
}

namespace System.Windows.Forms
{
    public enum DialogResult { None = 0, OK = 1, Cancel = 2, Abort = 3, Retry = 4, Ignore = 5, Yes = 6, No = 7 }
    public enum MessageBoxButtons { OK = 0, OKCancel = 1, AbortRetryIgnore = 2, YesNoCancel = 3, YesNo = 4, RetryCancel = 5 }
    public enum MessageBoxIcon { None = 0, Hand = 16, Error = 16, Stop = 16, Question = 32, Exclamation = 48, Warning = 48, Asterisk = 64, Information = 64 }

    /// <summary>No windows here: a message box writes its text to the run log and answers OK.</summary>
    public static class MessageBox
    {
        public static DialogResult Show(string text) => Show(text, null);

        public static DialogResult Show(string text, string caption)
        {
            Host.Log("[message box] " + (string.IsNullOrEmpty(caption) ? "" : caption + ": ") + text);
            return DialogResult.OK;
        }

        public static DialogResult Show(string text, string caption, MessageBoxButtons buttons) => Show(text, caption);

        public static DialogResult Show(string text, string caption, MessageBoxButtons buttons, MessageBoxIcon icon) => Show(text, caption);
    }
}
