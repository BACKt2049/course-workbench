// Build with the .NET Framework compiler. This updater only replaces one validated UI resource.
using System;
using System.IO;
using System.Text;
using System.Linq;
using System.Reflection;
using System.Security.Cryptography;
using System.Windows.Forms;
using Microsoft.Win32;

[assembly: AssemblyProduct("北洋工作台 · 协作动态")]
[assembly: AssemblyTitle("北洋工作台协作界面更新")]
[assembly: AssemblyVersion("4.1.0.0")]
[assembly: AssemblyFileVersion("4.1.0.0")]

static class Update {
    const string Key = @"Software\Microsoft\Windows\CurrentVersion\Uninstall\{3B5A2E84-D41C-4215-94D9-22F0933631B2}_is1";
    const string Caption = "北洋工作台 · 协作动态 4.1.0";
    static readonly UTF8Encoding UTF8 = new UTF8Encoding(false, true);

    static string Hash(string input) {
        using (var h = SHA256.Create())
            return BitConverter.ToString(h.ComputeHash(UTF8.GetBytes(input))).Replace("-", "").ToLowerInvariant();
    }
    static string Canonical(byte[] bytes) {
        return UTF8.GetString(bytes).Replace("\r\n", "\n");
    }
    static void Regular(string path) {
        if ((File.GetAttributes(path) & FileAttributes.ReparsePoint) != 0)
            throw new IOException("更新位置不能是链接。");
    }
    static string ReadPage(string path) {
        Regular(path);
        if (new FileInfo(path).Length > 200000) throw new IOException("界面文件大小异常。");
        return Canonical(File.ReadAllBytes(path));
    }
    static string Resource(string name) {
        using (var stream = Assembly.GetExecutingAssembly().GetManifestResourceStream(name))
        using (var reader = new StreamReader(stream, UTF8))
            return reader.ReadToEnd().TrimEnd('\n','\r');
    }
    static string Install(string root, bool undo, bool quiet) {
        if (String.IsNullOrEmpty(root) || !Path.IsPathRooted(root) || root.StartsWith(@"\\"))
            throw new IOException("没有找到当前用户安装的北洋工作台。");
        root = Path.GetFullPath(root);
        var folder = Path.Combine(root, @"_internal\bridge");
        Regular(root);
        Regular(Path.GetDirectoryName(folder));
        Regular(folder);
        var page = Path.Combine(folder, "workbench.html");
        var backup = page + ".before-collaboration-4.1.0";
        var original = ReadPage(page);
        var current = Hash(original);
        foreach (var line in Resource("versions").Split('\n')) {
            var fields = line.Trim().Split(' ');
            if (current == fields[undo ? 1 : 2]) return undo ? "已经是原版界面。" : "协作界面已是 4.1.0。";
            if (current != fields[undo ? 2 : 1]) continue;
            string action = undo ? "还原" : "更新";
            if (!quiet && MessageBox.Show(action + "北洋工作台 " + fields[0] +
                " 的协作界面？\n请先保存编辑并关闭工作台。\n仅替换工作台页面，保留全部数据和配置。",
                Caption, MessageBoxButtons.OKCancel, MessageBoxIcon.Information) != DialogResult.OK) return "";
            byte[] replacement;
            if (undo) {
                if (Hash(ReadPage(backup)) != fields[1]) throw new IOException("原版备份未通过校验。");
                replacement = File.ReadAllBytes(backup);
            } else {
                var html = original.Split('\n').ToList();
                foreach (var edit in Resource(fields[0]).Split('\n')) {
                    var op = edit.Trim().Split(' ');
                    int index = Int32.Parse(op[0]);
                    html.RemoveRange(index, Int32.Parse(op[1]));
                    html.InsertRange(index, UTF8.GetString(Convert.FromBase64String(op[2])).Split('\n'));
                }
                replacement = UTF8.GetBytes(String.Join("\n", html));
            }
            var expected = fields[undo ? 1 : 2];
            if (Hash(Canonical(replacement)) != expected) throw new IOException("更新结果校验失败，已取消写入。");
            var temp = Path.Combine(folder, Guid.NewGuid().ToString("N") + ".partial");
            try {
                using (var output = new FileStream(temp, FileMode.CreateNew, FileAccess.Write, FileShare.None)) {
                    output.Write(replacement, 0, replacement.Length);
                    output.Flush(true);
                }
                if (Hash(ReadPage(temp)) != expected || Hash(ReadPage(page)) != current)
                    throw new IOException("文件已经改变，请重试。");
                if (!undo) {
                    if (!File.Exists(backup)) File.Copy(page, backup, false);
                    if (Hash(ReadPage(backup)) != current) throw new IOException("已存在不同版本的备份，已停止更新。");
                }
                File.Replace(temp, page, null);
                if (Hash(ReadPage(page)) != expected) throw new IOException("安装后校验未通过，请从备份恢复。");
            } finally {
                if (File.Exists(temp)) File.Delete(temp);
            }
            return action + "完成。下次打开北洋工作台时生效。" + (undo ? "" : "\n入口位于 AI 助手 → 协作动态。");
        }
        throw new IOException("仅支持原版 4.0.5.1 或 4.0.6。当前页面版本不同或已被修改，未覆盖。");
    }
    [STAThread]
    static int Main(string[] args) {
        bool quiet = args.Contains("/quiet");
        try {
            bool undo = args.Contains("/rollback");
            var arg = args.FirstOrDefault(s => s.StartsWith("/dir="));
            if (args.Any(s => s != "/quiet" && s != "/rollback" && s != arg))
                throw new IOException("参数无效。可用参数为 /quiet、/rollback、/dir=安装目录。");
            string root = arg == null ? Registry.GetValue(@"HKEY_CURRENT_USER\" + Key, "InstallLocation", null) as string
                                      : arg.Substring(5);
            string message = Install(root, undo, quiet);
            if (!quiet && message.Length != 0) MessageBox.Show(message, Caption);
            return 0;
        } catch (Exception e) {
            if (!quiet) MessageBox.Show(e.Message, Caption, MessageBoxButtons.OK, MessageBoxIcon.Warning);
            return 1;
        }
    }
}
