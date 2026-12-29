using System;
using System.IO;
using System.Text;
using Mono.Cecil;
using Mono.Cecil.Cil;

public static class Dumper
{
    public static void Run(string asmPath, string outPath)
    {
        var sb = new StringBuilder();
        var asm = AssemblyDefinition.ReadAssembly(asmPath);
        var module = asm.MainModule;
        sb.AppendLine("=== Assembly: " + asm.FullName + " ===");
        foreach (var t in module.Types)
        {
            DumpType(t, sb, "");
        }
        File.WriteAllText(outPath, sb.ToString(), new UTF8Encoding(false));
    }

    static void DumpType(TypeDefinition t, StringBuilder sb, string indent)
    {
        sb.AppendLine();
        sb.AppendLine(indent + "TYPE: " + t.FullName + (t.IsEnum ? " (enum)" : ""));
        // fields
        foreach (var f in t.Fields)
        {
            string constStr = "";
            if (f.HasConstant) constStr = " = " + FormatConstant(f.Constant);
            else if (f.IsLiteral) constStr = " [literal]";
            sb.AppendLine(indent + "  FIELD: " + f.FieldType.FullName + " " + f.Name + constStr + (f.IsStatic ? " static" : "") + (f.IsInitOnly ? " readonly" : ""));
        }
        // methods
        foreach (var m in t.Methods)
        {
            sb.AppendLine(indent + "  METHOD: " + m.ReturnType.FullName + " " + m.Name + "(" + Params(m) + ")" + (m.IsStatic ? " static" : ""));
            if (m.HasBody)
            {
                foreach (var ins in m.Body.Instructions)
                {
                    sb.AppendLine(indent + "    " + ins.ToString());
                }
            }
            else
            {
                sb.AppendLine(indent + "    <no body / abstract / runtime>");
            }
        }
        foreach (var nt in t.NestedTypes)
            DumpType(nt, sb, indent + "  ");
    }

    static string Params(MethodDefinition m)
    {
        var s = "";
        foreach (var p in m.Parameters)
        {
            if (s.Length > 0) s += ", ";
            s += p.ParameterType.FullName + " " + p.Name;
        }
        return s;
    }

    static string FormatConstant(object c)
    {
        if (c == null) return "null";
        if (c is string) return "\"" + c + "\"";
        if (c is byte[]) { var a = (byte[])c; var s=""; foreach(var b in a) s += b.ToString("X2")+" "; return "["+s.Trim()+"]"; }
        return c.ToString();
    }
}
