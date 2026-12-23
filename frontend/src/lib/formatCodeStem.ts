const C_LIKE_START =
  /(?:#include\s*(?:<[^>]+>|"[^"]+")|#define\s+[A-Za-z_]\w*|\b(?:int|void|char|float|double|long|short|unsigned|bool|static|struct|class)\s+[A-Za-z_]\w*\s*\(|\b(?:int|char|float|double|long|short|unsigned|bool|struct|const|static)\s+\*?[A-Za-z_]\w*(?:\s*\[[^\]]*\])*\s*=|\b(?:for|while|if|switch)\s*\(|\bdo\s*\{|\b(?:printf|scanf|puts|gets|putchar|getchar|cout|cin|System\.out\.print(?:ln)?)\s*(?:\(|<<|>>))/;

const CJK_CHAR = /[\u4e00-\u9fff]/;

function isControlOrFuncBlock(code: string): boolean {
  // 排除纯数组/结构体初始化（例如 int a[4][4] = {{1,2},{3,4}};），仅识别控制流或函数体的大括号
  return /\b(?:do|for|while|if|else|switch|main)\b[^{;]*\{|\)\s*\{/.test(code);
}

function countTopLevelSemicolons(code: string): number {
  let count = 0;
  let parenDepth = 0;
  let inString: string | null = null;
  for (let i = 0; i < code.length; i++) {
    const ch = code[i];
    if (inString) {
      if (ch === "\\" && i + 1 < code.length) i++;
      else if (ch === inString) inString = null;
      continue;
    }
    if (ch === '"' || ch === "'") {
      inString = ch;
    } else if (ch === "(") {
      parenDepth++;
    } else if (ch === ")") {
      parenDepth = Math.max(0, parenDepth - 1);
    } else if (ch === ";" && parenDepth === 0) {
      count++;
    }
  }
  return count;
}

/** 从 start 起扫描代码段结束位置，在顶层语句结束且后面出现中文问句时截断。 */
function findCodeEnd(text: string, start: number): number {
  let braceDepth = 0;
  let parenDepth = 0;
  let inString: string | null = null;
  let lastStmtEnd = text.length;

  for (let i = start; i < text.length; i++) {
    const ch = text[i];
    if (inString) {
      if (ch === "\\" && i + 1 < text.length) i++;
      else if (ch === inString) inString = null;
      continue;
    }
    if (ch === '"' || ch === "'") {
      inString = ch;
      continue;
    }
    if (ch === "(") parenDepth++;
    else if (ch === ")") parenDepth = Math.max(0, parenDepth - 1);
    else if (ch === "{") braceDepth++;
    else if (ch === "}") {
      braceDepth = Math.max(0, braceDepth - 1);
      if (braceDepth === 0 && parenDepth === 0) {
        lastStmtEnd = i + 1;
      }
    } else if (ch === ";" && braceDepth === 0 && parenDepth === 0) {
      lastStmtEnd = i + 1;
    } else if (braceDepth === 0 && parenDepth === 0 && CJK_CHAR.test(ch)) {
      return lastStmtEnd;
    }
  }
  return text.length;
}

/** 将压成一行的 C/C++/Java 程序段整理成带缩进的多行代码。 */
export function prettifyInlineCLikeCode(code: string): string {
  const normalized = code.replace(/\r\n/g, "\n").trim();
  if (normalized.includes("\n")) return normalized;
  const lines: string[] = [];
  let current = "";
  let indent = 0;
  let inString: string | null = null;
  let parenDepth = 0;

  const pushLine = (extraIndent = 0) => {
    const trimmed = current.trim();
    if (trimmed) {
      lines.push(`${"  ".repeat(Math.max(0, indent + extraIndent))}${trimmed}`);
    }
    current = "";
  };

  for (let i = 0; i < normalized.length; i++) {
    const ch = normalized[i];
    if (inString) {
      current += ch;
      if (ch === "\\" && i + 1 < normalized.length) {
        current += normalized[++i];
      } else if (ch === inString) {
        inString = null;
      }
      continue;
    }
    if (ch === '"' || ch === "'") {
      inString = ch;
      current += ch;
      continue;
    }
    if (ch === "(") {
      parenDepth++;
      current += ch;
      continue;
    }
    if (ch === ")") {
      parenDepth = Math.max(0, parenDepth - 1);
      current += ch;
      continue;
    }
    if (ch === ">" && /^\s*#\s*include\b/.test(current)) {
      current += ch;
      pushLine();
      continue;
    }
    if (ch === "{" && parenDepth === 0) {
      current = current.trimEnd() + " {";
      pushLine();
      indent++;
      continue;
    }
    if (ch === "}" && parenDepth === 0) {
      pushLine();
      indent = Math.max(0, indent - 1);
      const rest = normalized.slice(i + 1).trimStart();
      if (/^(?:while\b|else\b)/.test(rest)) {
        // 保持 } while(...); 或 } else { 紧贴同一行，符合常规阅读习惯
        current = "} ";
        continue;
      }
      if (normalized[i + 1] === ";") {
        current = "};";
        i++;
      } else {
        current = "}";
      }
      pushLine();
      continue;
    }
    if (ch === ";" && parenDepth === 0) {
      current += ch;
      pushLine();
      continue;
    }
    if (ch === ":" && parenDepth === 0 && /^(?:case\b[^:]*|default)$/.test(current.trim())) {
      current += ch;
      pushLine(-1);
      continue;
    }
    current += ch;
  }
  pushLine();
  return lines.join("\n");
}

/** 识别题干中的 Markdown 代码块或被压成一行的程序段，返回适合 Markdown 渲染的文本。 */
export function formatCodeStem(raw: string): { markdown: boolean; text: string } {
  const trimmed = raw.trim();
  if (!trimmed) return { markdown: false, text: raw };
  if (/```/.test(trimmed)) {
    return { markdown: true, text: trimmed };
  }

  const match = C_LIKE_START.exec(trimmed);
  if (!match) {
    return { markdown: false, text: raw };
  }

  const codeStart = match.index;
  const codeEnd = findCodeEnd(trimmed, codeStart);
  const codeBody = trimmed.slice(codeStart, codeEnd).trim();
  if (!codeBody) {
    return { markdown: false, text: raw };
  }

  const hasIncludeOrMain = /#include\b|\bmain\s*\(/.test(codeBody);
  const hasBlock = isControlOrFuncBlock(codeBody) && codeBody.includes(";");
  const stmtCount = countTopLevelSemicolons(codeBody);

  if (!hasIncludeOrMain && !hasBlock && stmtCount < 2) {
    return { markdown: false, text: raw };
  }

  const prefix = trimmed.slice(0, codeStart).trim();
  const suffix = trimmed.slice(codeEnd).trim();
  const formatted = prettifyInlineCLikeCode(codeBody);
  const block = `\`\`\`c\n${formatted}\n\`\`\``;
  const parts = [prefix, block, suffix].filter(Boolean);
  return {
    markdown: true,
    text: parts.join("\n\n"),
  };
}
