import { describe, expect, it } from "vitest";
import { parseConfig } from "./config";

describe("runtime config", () => {
  it("defaults to development sign-in", () => {
    expect(parseConfig(undefined)).toEqual({ authMode: "dev", entra: null });
    expect(parseConfig({ authMode: "dev" })).toEqual({ authMode: "dev", entra: null });
  });

  it("reads the Entra settings", () => {
    const entra = { tenantId: "t", clientId: "c", apiScope: "api://x/access_as_user" };
    expect(parseConfig({ authMode: "entra", entra })).toEqual({ authMode: "entra", entra });
  });

  it("rejects incomplete Entra settings rather than falling back", () => {
    expect(() => parseConfig({ authMode: "entra", entra: { tenantId: "t" } })).toThrow(/FP_ENTRA_CLIENT_ID/);
  });
});
