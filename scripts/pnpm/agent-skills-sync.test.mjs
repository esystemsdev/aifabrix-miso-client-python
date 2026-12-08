import assert from "node:assert/strict";
import fs from "node:fs";
import os from "node:os";
import path from "node:path";
import test from "node:test";
import { fileURLToPath } from "node:url";

import {
  extractInputs,
  extractSection,
  parseSkillFrontmatter,
  replaceManagedSection,
  run,
} from "./agent-skills-sync.mjs";

const repoRoot = path.resolve(
  path.dirname(fileURLToPath(import.meta.url)),
  "../..",
);
const NAME = "miso-client-python-sample";
const tempRoots = [];

function tempDir(prefix) {
  const dir = fs.mkdtempSync(path.join(os.tmpdir(), prefix));
  tempRoots.push(dir);
  return dir;
}

test.after(() => {
  for (const dir of tempRoots) fs.rmSync(dir, { recursive: true, force: true });
});

function skillPath(root, name = NAME) {
  return path.join(root, ".cursor", "skills", name, "SKILL.md");
}

function writeSkill(
  root,
  name,
  description,
  body = "## Inputs\n\n- Requested outcome.\n",
) {
  fs.mkdirSync(path.dirname(skillPath(root, name)), { recursive: true });
  fs.writeFileSync(
    skillPath(root, name),
    `---\nname: ${name}\ndescription: >-\n  ${description}\n---\n\n# ${name}\n\n${body}`,
  );
}

function fixture() {
  const root = tempDir("miso-client-python-agent-skills-");
  writeSkill(root, NAME, "Do a sample workflow safely.");
  return root;
}

function withCodexHome(codexRoot, callback) {
  const previous = process.env.CODEX_HOME;
  process.env.CODEX_HOME = codexRoot;
  try {
    callback();
  } finally {
    if (previous === undefined) delete process.env.CODEX_HOME;
    else process.env.CODEX_HOME = previous;
  }
}

function listFiles(dir) {
  if (!fs.existsSync(dir)) return [];
  return fs.readdirSync(dir, { recursive: true }).sort();
}

const claudePointer = (root) =>
  path.join(root, ".claude", "skills", NAME, "SKILL.md");
const agentsFile = (root) => path.join(root, "AGENTS.md");

test("parses folded, quoted, and plain frontmatter values", () => {
  const folded =
    "---\nname: one\ndescription: >-\n  First line\n  second line\n---\n";
  assert.deepEqual(parseSkillFrontmatter(folded, "folded"), {
    name: "one",
    description: "First line second line",
  });
  const quoted = `---\nname: 'two'\ndescription: "Don't copy"\n---\n`;
  assert.equal(
    parseSkillFrontmatter(quoted, "quoted").description,
    "Don't copy",
  );
  const single = `---\nname: three\ndescription: 'It''s fine'\n---\n`;
  assert.equal(
    parseSkillFrontmatter(single, "single").description,
    "It's fine",
  );
});

test("unsupported, missing, or duplicate frontmatter is rejected", () => {
  const cases = [
    ["---\nname: one\ndescription: [\n---\n", /unsupported frontmatter syntax/],
    ["---\nname: one\ndescription: x\nmetadata:\n  repo: y\n---\n", /no value/],
    ["---\nname: one\n---\n", /description is required/],
    [
      "---\nname: one\nname: two\ndescription: x\n---\n",
      /duplicate frontmatter name/,
    ],
    [
      "---\nname: one\ndescription: a: b\n---\n",
      /unsupported frontmatter syntax/,
    ],
    ["# no frontmatter\n", /missing or unclosed frontmatter/],
  ];
  for (const [source, error] of cases) {
    assert.throws(() => parseSkillFrontmatter(source, "case"), error);
  }
});

test("extracts Inputs list items including continuation lines", () => {
  const contents =
    "# x\n\n## Inputs\n\n- First\n  continued\n- Second\n\n## Next\n\n- other\n";
  assert.equal(extractInputs(contents), "- First\n  continued\n- Second");
  assert.equal(extractInputs("# x\n\n## Inputs\n\nProse only.\n"), "");
});

test("router task routes are copied into AGENTS.md and tracked for drift", () => {
  const root = fixture();
  const router = path.join(root, ".cursor", "rules", "project-rules.mdc");
  fs.mkdirSync(path.dirname(router), { recursive: true });
  const table = "| Task | Read |\n| --- | --- |\n| Tests | `testing.md` |";
  fs.writeFileSync(
    router,
    `---\nalwaysApply: true\n---\n\n# Router\n\n## Route by task\n\n${table}\n\n## Precedence\n\nx\n`,
  );
  assert.equal(
    extractSection(fs.readFileSync(router, "utf8"), "## Route by task"),
    table,
  );
  run(["--repo-root", root]);
  const agents = fs.readFileSync(agentsFile(root), "utf8");
  assert.match(
    agents,
    /## Task routes[\s\S]*\| Tests \| `testing\.md` \|[\s\S]*## Miso Client Python skills/,
  );
  assert.doesNotMatch(agents, /## Precedence/);
  fs.writeFileSync(
    router,
    fs.readFileSync(router, "utf8").replace("testing.md", "tests.md"),
  );
  assert.throws(() => run(["--repo-root", root, "--check"]), /AGENTS\.md/);
  fs.writeFileSync(router, "# Router without routes\n");
  assert.throws(
    () => run(["--repo-root", root]),
    /Route by task" section is required/,
  );
});

test("invalid metadata fails before any output is written", () => {
  const root = fixture();
  fs.writeFileSync(
    skillPath(root),
    "---\nname: miso-client-python-sample\ndescription: [\n---\n",
  );
  assert.throws(() => run(["--repo-root", root]), /unsupported frontmatter/);
  assert.equal(fs.existsSync(agentsFile(root)), false);
  assert.equal(fs.existsSync(path.join(root, ".claude")), false);
});

test("canonical skills must declare Inputs, a matching name, and the repository prefix", () => {
  const noInputs = fixture();
  writeSkill(noInputs, NAME, "Sample.", "## Steps\n\n- Do it.\n");
  assert.throws(() => run(["--repo-root", noInputs]), /Inputs section/);

  const unprefixed = fixture();
  writeSkill(unprefixed, "sample", "Unprefixed.");
  assert.throws(
    () => run(["--repo-root", unprefixed]),
    /must start with miso-client-python-/,
  );

  const mismatched = fixture();
  fs.mkdirSync(
    path.join(mismatched, ".cursor", "skills", "miso-client-python-other"),
  );
  fs.copyFileSync(
    skillPath(mismatched),
    skillPath(mismatched, "miso-client-python-other"),
  );
  assert.throws(
    () => run(["--repo-root", mismatched]),
    /name must match directory/,
  );
  assert.equal(fs.existsSync(path.join(mismatched, ".claude")), false);
});

test("skill names are unique case-insensitively", () => {
  const root = fixture();
  writeSkill(root, "miso-client-python-SAMPLE", "Second sample.");
  assert.throws(() => run(["--repo-root", root]), /duplicate skill name/);
});

test("generation is idempotent and creates AGENTS.md when absent", () => {
  const root = fixture();
  run(["--repo-root", root]);
  const pointer = fs.readFileSync(claudePointer(root), "utf8");
  const agents = fs.readFileSync(agentsFile(root), "utf8");
  assert.match(pointer, /description: 'Do a sample workflow safely\.'/);
  assert.match(pointer, /## Inputs\n\n- Requested outcome\./);
  assert.match(
    pointer,
    /\.cursor\/skills\/miso-client-python-sample\/SKILL\.md/,
  );
  assert.doesNotMatch(
    pointer,
    /# miso-client-python-sample\n\n## Inputs[\s\S]*# miso-client-python-sample/,
  );
  assert.match(
    agents,
    /\$miso-client-python-sample.*\n {2}- \*\*Inputs:\*\*\n {4}- Requested outcome\./,
  );
  assert.match(agents, /prettier-ignore-start[\s\S]*prettier-ignore-end/);
  const mtime = fs.statSync(claudePointer(root)).mtimeMs;
  run(["--repo-root", root]);
  run(["--repo-root", root, "--check"]);
  assert.equal(fs.readFileSync(claudePointer(root), "utf8"), pointer);
  assert.equal(fs.readFileSync(agentsFile(root), "utf8"), agents);
  assert.equal(fs.statSync(claudePointer(root)).mtimeMs, mtime);
});

test("check reports missing, hand-edited, and stale canonical changes", () => {
  const root = fixture();
  assert.throws(
    () => run(["--repo-root", root, "--check"]),
    /differ from disk/,
  );
  run(["--repo-root", root]);
  fs.appendFileSync(claudePointer(root), "drift\n");
  assert.throws(
    () => run(["--repo-root", root, "--check"]),
    /\.claude\/skills\/miso-client-python-sample/,
  );
  run(["--repo-root", root]);
  writeSkill(root, NAME, "Changed description.");
  assert.throws(() => run(["--repo-root", root, "--check"]), /AGENTS\.md/);
});

test("generated YAML safely quotes apostrophes and parses back", () => {
  const root = fixture();
  writeSkill(root, NAME, "Don't copy a workflow body.");
  run(["--repo-root", root]);
  const contents = fs.readFileSync(claudePointer(root), "utf8");
  assert.match(contents, /description: "Don't copy a workflow body\."/);
  assert.equal(
    parseSkillFrontmatter(contents, "pointer").description,
    "Don't copy a workflow body.",
  );
});

test("renamed skills leave no stale generated pointer, but hand-written ones survive", () => {
  const root = fixture();
  run(["--repo-root", root]);
  const handWritten = path.join(
    root,
    ".claude",
    "skills",
    "personal",
    "SKILL.md",
  );
  const extraFile = path.join(
    path.dirname(claudePointer(root)),
    "personal-notes.md",
  );
  fs.mkdirSync(path.dirname(handWritten), { recursive: true });
  fs.writeFileSync(handWritten, "# personal skill\n");
  fs.writeFileSync(extraFile, "# local notes\n");
  fs.renameSync(
    path.join(root, ".cursor", "skills", NAME),
    path.join(root, ".cursor", "skills", "miso-client-python-renamed"),
  );
  writeSkill(root, "miso-client-python-renamed", "Renamed workflow.");
  assert.throws(
    () => run(["--repo-root", root, "--check"]),
    /differ from disk/,
  );
  run(["--repo-root", root]);
  assert.equal(fs.existsSync(claudePointer(root)), false);
  assert.equal(fs.readFileSync(extraFile, "utf8"), "# local notes\n");
  assert.equal(fs.readFileSync(handWritten, "utf8"), "# personal skill\n");
  run(["--repo-root", root, "--check"]);
});

test("managed index preserves outside content and refuses hand edits without --force", () => {
  const generated = replaceManagedSection("# Hand written\n\nIntro.\n", "body");
  const withFooter = `${generated}\n## Footer\n`;
  const updated = replaceManagedSection(withFooter, "new body");
  assert.match(updated, /^# Hand written\n\nIntro\.\n\n<!-- BEGIN/);
  assert.match(
    updated,
    /new body\n<!-- END GENERATED MISO-CLIENT-PYTHON SKILL INDEX -->\n\n## Footer\n$/,
  );
  assert.equal(replaceManagedSection(updated, "new body"), updated);
  const edited = generated.replace("body", "edited");
  assert.throws(() => replaceManagedSection(edited, "new body"), /hand-edited/);
  assert.match(replaceManagedSection(edited, "new body", true), /new body/);
  assert.throws(
    () =>
      replaceManagedSection(
        "<!-- BEGIN GENERATED MISO-CLIENT-PYTHON SKILL INDEX -->\n",
        "x",
      ),
    /incomplete managed markers/,
  );
});

test("a hand-edited AGENTS.md index blocks the whole run", () => {
  const root = fixture();
  run(["--repo-root", root]);
  const agents = fs.readFileSync(agentsFile(root), "utf8");
  fs.writeFileSync(
    agentsFile(root),
    agents.replace("Requested outcome", "Edited outcome"),
  );
  writeSkill(root, NAME, "Changed description.");
  const before = fs.readFileSync(claudePointer(root), "utf8");
  assert.throws(() => run(["--repo-root", root]), /hand-edited/);
  assert.equal(fs.readFileSync(claudePointer(root), "utf8"), before);
});

test("repository sync never writes to Codex home", () => {
  const root = fixture();
  const codexRoot = tempDir("miso-client-python-codex-home-");
  withCodexHome(codexRoot, () => run(["--repo-root", root]));
  assert.deepEqual(listFiles(codexRoot), []);
  assert.throws(
    () => run(["--repo-root", root, "--check", "--codex-home"]),
    /cannot be combined/,
  );
});

test("native Codex sync writes owned pointers and refuses foreign collisions unchanged", () => {
  const root = fixture();
  const codexRoot = tempDir("miso-client-python-codex-home-");
  const target = path.join(codexRoot, "skills", NAME, "SKILL.md");
  withCodexHome(codexRoot, () => run(["--repo-root", root, "--codex-home"]));
  assert.match(
    fs.readFileSync(target, "utf8"),
    /\(repo: aifabrix-miso-client-python\)/,
  );
  withCodexHome(codexRoot, () => run(["--repo-root", root, "--codex-home"]));

  const foreignRoot = fixture();
  const foreignHome = tempDir("miso-client-python-codex-home-");
  const foreign = path.join(foreignHome, "skills", NAME, "SKILL.md");
  fs.mkdirSync(path.dirname(foreign), { recursive: true });
  fs.writeFileSync(foreign, "# foreign skill\n");
  withCodexHome(foreignHome, () => {
    assert.throws(
      () => run(["--repo-root", foreignRoot, "--codex-home"]),
      /collision/,
    );
  });
  assert.equal(fs.readFileSync(foreign, "utf8"), "# foreign skill\n");
  assert.equal(fs.existsSync(agentsFile(foreignRoot)), false);
  assert.equal(fs.existsSync(path.join(foreignRoot, ".claude")), false);
});

test("a manually maintained Claude skill with the same name is preserved", () => {
  const root = fixture();
  const target = claudePointer(root);
  fs.mkdirSync(path.dirname(target), { recursive: true });
  fs.writeFileSync(target, "# handwritten skill\n");
  assert.throws(() => run(["--repo-root", root]), /collision/);
  assert.equal(fs.readFileSync(target, "utf8"), "# handwritten skill\n");
  assert.equal(fs.existsSync(agentsFile(root)), false);
});

test("symlinked output directories are rejected before files are written", () => {
  const root = fixture();
  const elsewhere = tempDir("miso-client-python-external-");
  fs.symlinkSync(elsewhere, path.join(root, ".claude"), "dir");
  assert.throws(() => run(["--repo-root", root]), /non-directory skill output/);
  assert.deepEqual(listFiles(elsewhere), []);
  assert.equal(fs.existsSync(agentsFile(root)), false);
});

test("unknown arguments are rejected", () => {
  assert.throws(() => run(["--bogus"]), /unknown or incomplete argument/);
});
