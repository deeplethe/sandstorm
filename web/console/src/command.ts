/** Split command words without executing shell expansion or substitution. */
export function commandArgs(command: string): string[] {
  const args: string[] = [];
  let word = "", quote = "", started = false;
  for (let i = 0; i < command.length; i++) {
    const c = command[i];
    if (quote === "'") {
      if (c === "'") quote = "";
      else word += c;
    } else if (c === "\\") {
      const next = command[++i];
      if (next === undefined) throw new Error("Command ends with an unfinished escape.");
      if (quote === '"' && !['$', '`', '"', '\\', '\n'].includes(next)) word += "\\";
      if (next !== "\n") { word += next; started = true; }
    } else if (quote && c === quote) {
      quote = "";
    } else if (!quote && (c === "'" || c === '"')) {
      quote = c; started = true;
    } else if (!quote && /\s/.test(c)) {
      if (started) { args.push(word); word = ""; started = false; }
    } else {
      word += c; started = true;
    }
  }
  if (quote) throw new Error("Command has an unclosed quote.");
  if (started) args.push(word);
  return args;
}
