import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import test from "node:test";
import { getMcpConfigForManifest, v0_4 } from "@anthropic-ai/mcpb/node";

const manifest = JSON.parse(readFileSync(new URL("../../manifest.json", import.meta.url)));
const schema = v0_4.McpbManifestSchema;

test("the source distribution's environment example contains only public defaults", () => {
  const example = readFileSync(new URL("../../.env.example", import.meta.url), "utf8");
  const defaults = new Map(Object.entries({
    RADARR_URL: "http://your-arr-host:7878",
    RADARR_API_KEY: "your-radarr-api-key-here",
    SONARR_URL: "http://your-arr-host:8989",
    SONARR_API_KEY: "your-sonarr-api-key-here",
    QUALITY_PROFILE_ID: "1",
    ARR_MCP_READ_ONLY: "false",
    ARR_MCP_CONFIRM_ADDS: "false",
    ARR_MCP_TRANSPORT: "http",
    ARR_MCP_HOST: "127.0.0.1",
    ARR_MCP_BIND_ADDRESS: "127.0.0.1",
    ARR_MCP_PORT: "8000",
  }));
  const seen = new Set();
  for (const [index, line] of example.split(/\r?\n/).entries()) {
    if (!line.trim() || line.trimStart().startsWith("#")) continue;
    const match = /^([A-Z_0-9]+)=(.*)$/.exec(line);
    // Never include the submitted value in a CI log.
    assert.ok(match && !seen.has(match[1]) && match[2] === (defaults.get(match[1]) ?? ""),
      `Use a public placeholder or leave the value blank on line ${index + 1}`);
    seen.add(match[1]);
  }
  for (const key of [...defaults.keys(), ...Object.keys(manifest.server.mcp_config.env)]) {
    assert.ok(seen.has(key), `Missing example setting for ${key}`);
  }
});

test("desktop settings ship without service locations, paths or credentials", () => {
  const env = manifest.server.mcp_config.env;
  for (const [name, setting] of Object.entries(manifest.user_config)) {
    const key = ["read_only", "confirm_adds"].includes(name)
      ? "ARR_MCP_" + name.toUpperCase()
      : name.toUpperCase();
    assert.ok(env[key] === "${user_config." + name + "}", `Unexpected binding for ${key}`);
    if (name === "quality_profile_id" || setting.type === "boolean") continue;
    assert.ok((setting.default ?? "") === "", `Nonempty desktop default for ${key}`);
  }
  assert.equal(Object.keys(env).length, Object.keys(manifest.user_config).length);
});

// MCPB currently requests Zod 3; exercise the schema under our patched Zod 4 override.
test("manifest validation preserves runtime arguments and sensitive configuration", () => {
  assert.deepEqual(schema.parse(manifest), manifest);
});

for (const [name, mutate] of [
  ["invalid runtime", (value) => { value.server.type = "invalid"; }],
  ["non-string environment value", (value) => { value.server.mcp_config.env.RADARR_URL = 42; }],
  ["invalid user configuration", (value) => { value.user_config.radarr_api_key.sensitive = "true"; }],
  ["unknown field", (value) => { value.unexpected = true; }],
  ["missing entry point", (value) => { delete value.server.entry_point; }],
]) {
  test(`manifest validation rejects ${name}`, () => {
    const invalid = structuredClone(manifest);
    mutate(invalid);
    const result = schema.safeParse(invalid);
    assert.equal(result.success, false);
    assert.ok(result.error.issues.length > 0);
  });
}

test("a minimal desktop configuration uses root discovery and can opt into read-only mode", async () => {
  const userConfig = {
    radarr_url: "https://radarr.test",
    radarr_api_key: "test-movie-key",
    sonarr_url: "https://sonarr.test",
    sonarr_api_key: "test-show-key",
  };
  const extensionPath = "/tmp/Arr Assistant";
  const resolve = (overrides) =>
    getMcpConfigForManifest({
      manifest,
      extensionPath,
      systemDirs: {},
      pathSeparator: "/",
      userConfig: { ...userConfig, ...overrides },
    });
  const launch = await resolve({});
  assert.ok(launch.args.includes(extensionPath));
  assert.equal(launch.env.RADARR_ROOT_FOLDER, "");
  assert.equal(launch.env.SONARR_ROOT_FOLDER, "");
  assert.equal(launch.env.QUALITY_PROFILE_ID, "1");
  assert.equal(launch.env.RADARR_QUALITY_PROFILE_ID, "");
  assert.equal(launch.env.SONARR_QUALITY_PROFILE_ID, "");
  assert.equal(launch.env.ARR_MCP_READ_ONLY, "false");
  assert.equal(launch.env.ARR_MCP_CONFIRM_ADDS, "false");
  assert.equal(launch.env.ARR_MCP_STATE_DIR, "");
  assert.equal(launch.env.ARR_MCP_STALLED_HOURS, "");
  assert.ok(!JSON.stringify(launch).includes("${user_config."));

  const custom = await resolve({
    read_only: true, sonarr_root_folder: "/anime", confirm_adds: true,
    arr_mcp_state_dir: "/private/arr history", arr_mcp_stalled_hours: "6",
    radarr_quality_profile_id: "3", sonarr_quality_profile_id: "4",
    jellyfin_url: "https://stream.test", jellyfin_api_key: "test-jf",
    jellyfin_user_id: "12345678-abcd-4455-8888-123456789abc",
  });
  assert.equal(custom.env.ARR_MCP_READ_ONLY, "true");
  assert.equal(custom.env.ARR_MCP_CONFIRM_ADDS, "true");
  assert.equal(custom.env.ARR_MCP_STATE_DIR, "/private/arr history");
  assert.equal(custom.env.ARR_MCP_STALLED_HOURS, "6");
  assert.equal(custom.env.SONARR_ROOT_FOLDER, "/anime");
  assert.equal(custom.env.RADARR_QUALITY_PROFILE_ID, "3");
  assert.equal(custom.env.SONARR_QUALITY_PROFILE_ID, "4");
  assert.equal(custom.env.JELLYFIN_URL, "https://stream.test");
  assert.equal(custom.env.JELLYFIN_API_KEY, "test-jf");
  assert.equal(custom.env.JELLYFIN_USER_ID, "12345678-abcd-4455-8888-123456789abc");
});

test("Jellyfin is optional and its API key is sensitive", async () => {
  assert.equal(manifest.user_config.jellyfin_api_key.sensitive, true);
  for (const key of ["jellyfin_url", "jellyfin_api_key", "jellyfin_user_id"]) {
    assert.equal(manifest.user_config[key].required, false);
    assert.equal(manifest.user_config[key].default, "");
    assert.equal(manifest.server.mcp_config.env[key.toUpperCase()], "${user_config." + key + "}");
  }
});

test("optional service settings default to blank and credentials are marked sensitive", () => {
  const env = manifest.server.mcp_config.env;
  for (const key of Object.keys(env)) {
    const setting = manifest.user_config[key.toLowerCase()];
    if (key.endsWith("_API_KEY") || key.endsWith("_PASSWORD")) {
      assert.equal(setting.sensitive, true, key);
    }
    if (/^(QBITTORRENT|SABNZBD|PROWLARR|SEERR)_/.test(key)) {
      assert.equal(setting.required, false, key);
      assert.equal(setting.default, "", key);
      assert.equal(env[key], "${user_config." + key.toLowerCase() + "}");
    }
  }
});
