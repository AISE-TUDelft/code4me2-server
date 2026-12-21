import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import ResearchJoin from "../ResearchJoin";
import * as api from "../../../utils/api";
import { formatDate } from "../../../utils/format";
import { RESEARCH_JOIN_INTENT_KEY } from "../ResearchJoin";

jest.mock("../../../utils/api");

const renderJoin = (props = {}, path = "/research/join") =>
  render(
    <MemoryRouter future={{ v7_startTransition: true, v7_relativeSplatPath: true }} initialEntries={[path]}>
      <ResearchJoin {...props} />
    </MemoryRouter>,
  );

test("resolves a study and joins through the browser consent flow", async () => {
  api.resolveResearchJoinCode.mockResolvedValue({
    ok: true,
    data: { study: { studyId: "study-1", name: "Pilot study", description: "A short study" }, consentText: "I agree." },
  });
  api.redeemResearchJoinCode.mockResolvedValue({ ok: true, data: { study_id: "study-1", status: "ACTIVE" } });

  renderJoin();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));

  expect(await screen.findByText("Pilot study")).toBeInTheDocument();
  expect(screen.getByText("A short study")).toBeInTheDocument();
  expect(screen.getByText("I agree.")).toBeInTheDocument();
  fireEvent.click(screen.getByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Accept and join" }));

  await waitFor(() => {
    expect(api.redeemResearchJoinCode).toHaveBeenCalledWith("JOIN1234", true);
    expect(screen.getByRole("status")).toHaveTextContent(/enrollment complete/i);
  });
});

test("persists only a bounded join intent and redirects to login on 401", async () => {
  api.resolveResearchJoinCode.mockResolvedValue({ ok: false, status: 401, code: "AUTHENTICATION_REQUIRED" });
  const assign = jest.fn();
  Object.defineProperty(window, "location", { configurable: true, value: { assign } });
  renderJoin();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  await waitFor(() => expect(assign).toHaveBeenCalledWith("/login"));
  expect(sessionStorage.getItem(RESEARCH_JOIN_INTENT_KEY)).toBe("JOIN1234");
  expect(assign.mock.calls[0][0]).not.toContain("JOIN1234");
});

test("restores pending code and clears it after successful reuse", async () => {
  sessionStorage.setItem(RESEARCH_JOIN_INTENT_KEY, "JOIN1234");
  api.resolveResearchJoinCode.mockResolvedValue({ ok: true, data: { study: { name: "Pilot study" }, consentText: "I agree." } });
  api.redeemResearchJoinCode.mockResolvedValue({ ok: true, data: { enrollment_id: "e-1", assignment_id: "a-1", agent_profile_id: "p-1", reused: true } });
  renderJoin();
  expect(screen.getByLabelText("Join code")).toHaveValue("JOIN1234");
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  fireEvent.click(await screen.findByRole("checkbox"));
  fireEvent.click(await screen.findByRole("button", { name: "Accept and join" }));
  await waitFor(() => expect(api.redeemResearchJoinCode).toHaveBeenCalledWith("JOIN1234", true));
  expect(sessionStorage.getItem(RESEARCH_JOIN_INTENT_KEY)).toBeNull();
  await waitFor(() => expect(screen.getByRole("status")).toHaveTextContent(/already enrolled/i));
});

test.each(["STUDY_STOPPED", "ALREADY_ENROLLED", "ACTIVE_ENROLLMENT_EXISTS", "CONSENT_REQUIRED"])("renders typed %s state", async (code) => {
  api.resolveResearchJoinCode.mockResolvedValue({ ok: false, code, status: code === "CONSENT_REQUIRED" ? 422 : 409, error: code });
  renderJoin();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  expect(await screen.findByRole("alert")).toBeInTheDocument();
});

test("an opted-out account is pointed to Privacy & data and the join intent is dropped", async () => {
  api.resolveResearchJoinCode.mockResolvedValue({ ok: true, data: { study: { name: "Pilot study" }, consentText: "I agree." } });
  api.redeemResearchJoinCode.mockResolvedValue({
    ok: false,
    status: 409,
    code: "DATA_COLLECTION_OPTED_OUT",
    error: "Data collection is turned off for this account.",
  });
  renderJoin({ user: { email: "p@example.com" } });
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  fireEvent.click(await screen.findByRole("checkbox"));
  // A pending intent (e.g. from a login redirect) is cleared by the refusal itself.
  sessionStorage.setItem(RESEARCH_JOIN_INTENT_KEY, "JOIN1234");
  fireEvent.click(screen.getByRole("button", { name: "Accept and join" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "You have opted out of data collection. Turn it back on in Privacy & data to join a study.",
  );
  expect(screen.getByRole("link", { name: "Privacy & data" })).toHaveAttribute("href", "/settings/privacy");
  expect(sessionStorage.getItem(RESEARCH_JOIN_INTENT_KEY)).toBeNull();
});

test("requires consent before joining", async () => {
  api.resolveResearchJoinCode.mockResolvedValue({
    ok: true,
    data: { study: { studyId: "study-1", name: "Pilot study" } },
  });

  renderJoin();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  fireEvent.click(await screen.findByRole("button", { name: "Accept and join" }));

  expect(api.redeemResearchJoinCode).not.toHaveBeenCalled();
  expect(screen.getByRole("alert")).toHaveTextContent(/accept the consent/i);
});

const ACTIVE_ENROLLMENT = {
  enrollment_id: "e-1",
  participant_code: "P-7F3A",
  study_id: "s-1",
  status: "ACTIVE",
  enrolled_at: "2026-09-20T10:00:00Z",
  consent_accepted_at: "2026-09-20T10:00:00Z",
  study: {
    study_id: "s-1",
    name: "Context window pilot",
    description: "Compare two agent configurations.",
    research_status: "ACTIVE",
    starts_at: "2026-09-01T00:00:00Z",
    ends_at: "2099-01-01T00:00:00Z",
    collection: { allowed_field_classes: ["STRUCTURAL", "METRICS"], content_capture: false },
  },
  runtime: { framework_version: "goose", display_name: "Goose (install on your machine)" },
  sessions: { total: 3, active: 0, last_activity_at: "2026-09-23T12:00:00Z" },
  activity: { prompts: 12, tool_calls: 40, last_event_at: "2026-09-23T12:00:00Z" },
};

// Still ACTIVE after its end date: the server does not close it by itself.
const ENDED_ENROLLMENT = { ...ACTIVE_ENROLLMENT, study: { ...ACTIVE_ENROLLMENT.study, ends_at: "2020-01-01T00:00:00Z" } };

const SECOND_STUDY = { ok: true, data: { study: { studyId: "s-2", name: "Second study" }, consentText: "I agree." } };

test("My studies shows the current study, what it collects and setup steps", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ACTIVE_ENROLLMENT] });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText("Context window pilot")).toBeInTheDocument();
  expect(screen.getByText("P-7F3A")).toBeInTheDocument();
  expect(screen.getByText("Goose (install on your machine)")).toBeInTheDocument();
  expect(screen.getByText("Install Goose")).toBeInTheDocument();
  expect(screen.getByText(/Your prompts, code and tool output are not collected/i)).toBeInTheDocument();
  // Participants stay blind to their arm: no profile names or models.
  expect(screen.queryByText(/profile/i)).not.toBeInTheDocument();
  // One active study at a time: the join form is behind a button.
  expect(screen.queryByLabelText("Join code")).not.toBeInTheDocument();
  fireEvent.click(screen.getByRole("button", { name: /enter a join code/i }));
  expect(screen.getByLabelText("Join code")).toBeInTheDocument();
});

test.each([
  ["a connected IDE without activity", { total: 2, active: 1, last_activity_at: null }, "Connected, no activity yet"],
  ["no IDE session", { total: 0, active: 0, last_activity_at: null }, "No IDE session yet"],
])("My studies tells %s apart", async (_label, sessions, detail) => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [{ ...ACTIVE_ENROLLMENT, sessions }] });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText(detail)).toBeInTheDocument();
  expect(screen.queryByText(/Last active/)).not.toBeInTheDocument();
});

test("My studies lists content capture whenever the study stores content", async () => {
  // Content is stored with the flag and consent even when CONTENT is not declared.
  const capturing = {
    ...ACTIVE_ENROLLMENT,
    study: {
      ...ACTIVE_ENROLLMENT.study,
      collection: { allowed_field_classes: ["STRUCTURAL", "METRICS"], content_capture: true },
    },
  };
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [capturing] });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(
    await screen.findByText("Your prompts, the agent's responses and reasoning, tool arguments and output, and file contents"),
  ).toBeInTheDocument();
  expect(screen.getByText("Sensitive")).toBeInTheDocument();
  expect(screen.queryByText(/are not collected/i)).not.toBeInTheDocument();
});

const withCollection = (collection) => ({
  ...ACTIVE_ENROLLMENT,
  study: { ...ACTIVE_ENROLLMENT.study, collection },
});

const EVENTS =
  "Which events happened and when, in the agent and in your IDE (for example files opened, edited and saved, and runs), with timings, counts, sizes and token usage";
const ACTIVITY =
  "Details of what the agent and your IDE did: tools run, approvals, runs and errors. Tool titles and error messages are kept; they can contain full command lines, file paths, search terms and URLs.";
const USAGE = "Measurements and system details: timings, token counts, edit sizes, exit codes, software versions and platform details";
const FILES =
  "Which files you work in: file types and languages, and possibly file paths and symbol or repository names (never file contents)";
const FILES_HASHED =
  "Which file types and languages you work in, stored as unsalted hashes (easy to reverse for common values; never file contents)";

test("My studies lists what the policy actually collects, not the declared names", async () => {
  // DIAGNOSTICS enables all agent-activity metadata at runtime, not only errors.
  api.getMyResearchEnrollments.mockResolvedValue({
    ok: true,
    data: [withCollection({ allowed_field_classes: ["METRICS", "DIAGNOSTICS"], content_capture: false })],
  });
  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText(ACTIVITY)).toBeInTheDocument();
  expect(screen.getByText(USAGE)).toBeInTheDocument();
  // Event records are kept whatever the policy.
  expect(screen.getByText(EVENTS)).toBeInTheDocument();
  // Code metadata was not declared: it is still stored, as hashes.
  expect(screen.getByText(FILES_HASHED)).toBeInTheDocument();
  expect(screen.queryByText(FILES)).not.toBeInTheDocument();
});

test.each([
  ["runtime names and SECRET", ["SYSTEM", "BEHAVIORAL", "SECRET"], [EVENTS, ACTIVITY, USAGE, FILES_HASHED]],
  ["a legacy SECRET-only policy", ["SECRET"], [EVENTS, ACTIVITY, USAGE, FILES]],
  ["both vocabularies", ["STRUCTURAL", "SYSTEM", "BEHAVIORAL", "CODE_METADATA"], [EVENTS, ACTIVITY, USAGE, FILES]],
])("My studies explains %s without raw or repeated names", async (_label, classes, expected) => {
  api.getMyResearchEnrollments.mockResolvedValue({
    ok: true,
    data: [withCollection({ allowed_field_classes: classes, content_capture: false })],
  });
  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText(expected[0])).toBeInTheDocument();
  for (const label of expected) expect(screen.getAllByText(label)).toHaveLength(1);
  expect(screen.getAllByRole("listitem").filter((item) => item.closest(".participant-collect"))).toHaveLength(expected.length);
  expect(screen.queryByText(/SECRET|SYSTEM|BEHAVIORAL|STRUCTURAL/)).not.toBeInTheDocument();
});

test("the join route always shows the join form, even with an active study", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ACTIVE_ENROLLMENT] });

  renderJoin({ user: { email: "p@example.com" } }, "/research/join");

  expect(await screen.findByText("Context window pilot")).toBeInTheDocument();
  expect(screen.getByLabelText("Join code")).toBeInTheDocument();
});

test("an active participant entering another study's code is told how to leave, not asked for consent", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ACTIVE_ENROLLMENT] });
  api.resolveResearchJoinCode.mockResolvedValue({
    ok: true,
    data: { study: { studyId: "s-2", name: "Second study" }, consentText: "I agree." },
  });

  renderJoin({ user: { email: "p@example.com" } }, "/research/join");
  expect(await screen.findByText("Context window pilot")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN5678" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));

  await screen.findByText(/so you can't join “Second study” yet/);
  // The warning is the only status on the page: the review notice is not shown.
  expect(screen.getByRole("status")).toHaveTextContent(
    `You are taking part in “Context window pilot”. You can take part in one study at a time, so you can't join “Second study” yet. Wait until your current study ends on ${formatDate(ACTIVE_ENROLLMENT.study.ends_at)}, or withdraw from it in Privacy & data (you cannot undo this or rejoin it). Withdrawing turns off data collection; turn it back on before you join. Data already collected stays stored unless you erase it.`,
  );
  expect(screen.getByRole("link", { name: "Privacy & data" })).toHaveAttribute("href", "/settings/privacy");
  expect(screen.queryByRole("button", { name: "Accept and join" })).not.toBeInTheDocument();
  expect(screen.queryByRole("checkbox")).not.toBeInTheDocument();
  expect(screen.queryByText("I agree.")).not.toBeInTheDocument();
  expect(api.redeemResearchJoinCode).not.toHaveBeenCalled();

  fireEvent.click(screen.getByRole("button", { name: "Use a different code" }));
  expect(screen.queryByText(/can't join “Second study”/)).not.toBeInTheDocument();
  expect(screen.getByLabelText("Join code")).not.toBeDisabled();
});

test("an active participant entering their own study's code still sees the review", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ACTIVE_ENROLLMENT] });
  api.resolveResearchJoinCode.mockResolvedValue({
    ok: true,
    data: { study: { studyId: "s-1", name: "Context window pilot" }, consentText: "I agree." },
  });

  renderJoin({ user: { email: "p@example.com" } }, "/research/join");
  expect(await screen.findByText("Context window pilot")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));

  expect(await screen.findByRole("button", { name: "Accept and join" })).toBeInTheDocument();
  expect(screen.getByText("I agree.")).toBeInTheDocument();
  expect(screen.getByRole("checkbox")).toBeInTheDocument();
  expect(screen.getByRole("status")).toHaveTextContent("Review the study details and accept consent to join.");
  expect(screen.queryByText(/can't join/)).not.toBeInTheDocument();
});

test("a current study past its end date must be closed by the research team, not waited out or withdrawn from", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ENDED_ENROLLMENT] });
  api.resolveResearchJoinCode.mockResolvedValue(SECOND_STUDY);

  renderJoin({ user: { email: "p@example.com" } }, "/research/join");
  expect(await screen.findByText("Context window pilot")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN5678" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));

  await screen.findByText(/so you can't join “Second study” yet/);
  expect(screen.getByRole("status")).toHaveTextContent(
    "You are taking part in “Context window pilot”. You can take part in one study at a time, so you can't join “Second study” yet. Your current study has passed its end date but is still open on the platform: ask the research team to close it, quoting your participant code P-7F3A.",
  );
  expect(screen.getByRole("status")).not.toHaveTextContent(/wait|withdraw/i);
  expect(screen.queryByRole("link", { name: "Privacy & data" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Accept and join" })).not.toBeInTheDocument();
});

test("a code for a study taken part in before cannot be joined again, so withdrawing is not suggested", async () => {
  const earlier = {
    ...ACTIVE_ENROLLMENT,
    enrollment_id: "e-0",
    participant_code: "P-0001",
    study_id: "s-2",
    status: "COMPLETED",
    study: { ...ACTIVE_ENROLLMENT.study, study_id: "s-2", name: "Second study" },
  };
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ACTIVE_ENROLLMENT, earlier] });
  api.resolveResearchJoinCode.mockResolvedValue(SECOND_STUDY);

  renderJoin({ user: { email: "p@example.com" } }, "/research/join");
  expect(await screen.findByText("Previous studies")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN5678" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));

  await screen.findByText(/cannot join it again/);
  expect(screen.getByRole("status")).toHaveTextContent(
    "You have already taken part in “Second study” and cannot join it again.",
  );
  expect(screen.getByRole("status")).not.toHaveTextContent(/wait|withdraw/i);
  expect(screen.queryByRole("link", { name: "Privacy & data" })).not.toBeInTheDocument();
  expect(screen.queryByRole("button", { name: "Accept and join" })).not.toBeInTheDocument();
});

test("the enrollment list is refreshed with the code, so a study left since the page loaded no longer blocks", async () => {
  api.getMyResearchEnrollments
    .mockResolvedValue({ ok: true, data: [{ ...ACTIVE_ENROLLMENT, status: "WITHDRAWN" }] })
    .mockResolvedValueOnce({ ok: true, data: [ACTIVE_ENROLLMENT] });
  api.resolveResearchJoinCode.mockResolvedValue(SECOND_STUDY);

  renderJoin({ user: { email: "p@example.com" } }, "/research/join");
  expect(await screen.findByText("Install Goose")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN5678" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));

  expect(await screen.findByRole("button", { name: "Accept and join" })).toBeInTheDocument();
  expect(screen.queryByText(/can't join/)).not.toBeInTheDocument();
  expect(api.getMyResearchEnrollments).toHaveBeenCalledTimes(2);
  // The page shows the fresh list too.
  expect(screen.getByText("Withdrawn by you")).toBeInTheDocument();
  expect(screen.queryByText("Install Goose")).not.toBeInTheDocument();
});

test.each([
  ["an error", () => api.getMyResearchEnrollments.mockResolvedValueOnce({ ok: false, status: 503, error: "unavailable" })],
  ["a thrown error", () => api.getMyResearchEnrollments.mockRejectedValueOnce(new Error("network down"))],
])("when refreshing the enrollment list fails with %s, the review is shown and the server decides", async (_label, fail) => {
  api.getMyResearchEnrollments.mockResolvedValueOnce({ ok: true, data: [ACTIVE_ENROLLMENT] });
  fail();
  api.resolveResearchJoinCode.mockResolvedValue(SECOND_STUDY);

  renderJoin({ user: { email: "p@example.com" } }, "/research/join");
  expect(await screen.findByText("Install Goose")).toBeInTheDocument();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN5678" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));

  expect(await screen.findByRole("button", { name: "Accept and join" })).toBeInTheDocument();
  expect(screen.getByText("I agree.")).toBeInTheDocument();
  expect(screen.queryByText(/can't join/)).not.toBeInTheDocument();
  expect(api.getMyResearchEnrollments).toHaveBeenCalledTimes(2);
});

test("a blocked code stays remembered for after leaving the current study, and is dropped once it opens the review", async () => {
  // A join intent saved before the login redirect.
  sessionStorage.setItem(RESEARCH_JOIN_INTENT_KEY, "JOIN5678");
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ACTIVE_ENROLLMENT] });
  api.resolveResearchJoinCode.mockResolvedValue(SECOND_STUDY);

  const { unmount } = renderJoin({ user: { email: "p@example.com" } }, "/research/join");
  expect(await screen.findByText("Install Goose")).toBeInTheDocument();
  expect(screen.getByLabelText("Join code")).toHaveValue("JOIN5678");
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  await screen.findByText(/so you can't join “Second study” yet/);
  expect(sessionStorage.getItem(RESEARCH_JOIN_INTENT_KEY)).toBe("JOIN5678");
  unmount();

  // Back after withdrawing: the code is filled in again and now opens the review.
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [{ ...ACTIVE_ENROLLMENT, status: "WITHDRAWN" }] });
  renderJoin({ user: { email: "p@example.com" } }, "/research/join");
  expect(await screen.findByText("Previous studies")).toBeInTheDocument();
  expect(screen.getByLabelText("Join code")).toHaveValue("JOIN5678");
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  expect(await screen.findByRole("button", { name: "Accept and join" })).toBeInTheDocument();
  expect(sessionStorage.getItem(RESEARCH_JOIN_INTENT_KEY)).toBeNull();
});

test("the active-enrollment refusal points to Privacy & data", async () => {
  api.resolveResearchJoinCode.mockResolvedValue({ ok: true, data: { study: { name: "Pilot study" }, consentText: "I agree." } });
  api.redeemResearchJoinCode.mockResolvedValue({
    ok: false,
    status: 409,
    code: "ACTIVE_ENROLLMENT_EXISTS",
    error: "an active enrollment already exists",
  });
  renderJoin({ user: { email: "p@example.com" } });
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  fireEvent.click(await screen.findByRole("checkbox"));
  fireEvent.click(screen.getByRole("button", { name: "Accept and join" }));

  expect(await screen.findByRole("alert")).toHaveTextContent(
    "You are already taking part in another study, and you can take part in one study at a time. Wait until it ends, or withdraw from it in Privacy & data (you cannot undo this or rejoin it); if its end date has passed, ask the research team to close it instead. Withdrawing turns off data collection; turn it back on before you join. Data already collected stays stored unless you erase it.",
  );
  expect(screen.getByRole("link", { name: "Privacy & data" })).toHaveAttribute("href", "/settings/privacy");
});

test("My studies says the current study must end or be withdrawn from before joining another", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ACTIVE_ENROLLMENT] });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  const invitation = await screen.findByText(/To join another, wait until this one ends/);
  expect(invitation).toHaveTextContent(
    `You can take part in one study at a time. To join another, wait until this one ends on ${formatDate(ACTIVE_ENROLLMENT.study.ends_at)} or withdraw from it in Privacy & data first (you cannot undo this or rejoin it).`,
  );
  expect(screen.getByRole("link", { name: "Privacy & data" })).toHaveAttribute("href", "/settings/privacy");
  expect(screen.getByRole("button", { name: /enter a join code/i })).toBeInTheDocument();
});

test("My studies asks for a study past its end date to be closed before joining another", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [ENDED_ENROLLMENT] });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  const invitation = await screen.findByText(/has passed its end date/);
  expect(invitation).toHaveTextContent(
    "You can take part in one study at a time. This one has passed its end date but is still open on the platform: to join another, ask the research team to close it, quoting your participant code P-7F3A.",
  );
  expect(invitation).not.toHaveTextContent(/wait|withdraw/i);
  expect(screen.queryByRole("link", { name: "Privacy & data" })).not.toBeInTheDocument();
});

test("earlier studies are listed with their final status", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({
    ok: true,
    data: [{ ...ACTIVE_ENROLLMENT, status: "COMPLETED" }],
  });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText("Previous studies")).toBeInTheDocument();
  expect(screen.getByText("Completed")).toBeInTheDocument();
});

test("a study you withdrew from is labelled as your withdrawal", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({ ok: true, data: [{ ...ACTIVE_ENROLLMENT, status: "WITHDRAWN" }] });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText("Previous studies")).toBeInTheDocument();
  expect(screen.getByText("Withdrawn by you")).toBeInTheDocument();
});

const SHARED_BUDGET = {
  unit: "USD",
  limit: 10000000,
  consumed: 2500000,
  reserved: 0,
  remaining: 7500000,
  fraction_used: 0.25,
  warning_fraction: 0.8,
  warning: false,
  exhausted: false,
  exhausted_at: null,
  as_of: "2026-09-23T12:00:00Z",
};

test("My studies shows the budget the study provides, arm-blind, and the shared-key Goose setup", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({
    ok: true,
    data: [
      {
        ...ACTIVE_ENROLLMENT,
        runtime: { framework_version: "goose", display_name: "Goose (install on your machine)", credentials: "shared" },
        budget: SHARED_BUDGET,
      },
    ],
  });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText("Budget remaining")).toBeInTheDocument();
  expect(screen.getByText("$7.50")).toBeInTheDocument();
  expect(screen.getByText("of $10.00 provided by the study")).toBeInTheDocument();
  expect(
    screen.getByText(/The study provides the model access: you do not need your own provider account or API key/),
  ).toBeInTheDocument();
  expect(screen.queryByText(/sign in to it with your own account/)).not.toBeInTheDocument();
  // Still arm-blind: no profile, model name or price anywhere.
  expect(screen.queryByText(/profile|model-a|price/i)).not.toBeInTheDocument();
});

test("My studies says when the budget is exhausted", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({
    ok: true,
    data: [
      {
        ...ACTIVE_ENROLLMENT,
        runtime: { framework_version: "goose", display_name: "Goose (install on your machine)", credentials: "shared" },
        budget: {
          ...SHARED_BUDGET,
          consumed: 10000000,
          remaining: 0,
          fraction_used: 1,
          warning: true,
          exhausted: true,
          exhausted_at: "2026-09-22T12:00:00Z",
        },
      },
    ],
  });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText("Exhausted")).toBeInTheDocument();
  expect(screen.getByText(/ask the research team for a top-up/)).toBeInTheDocument();
  expect(screen.queryByText("$0.00")).not.toBeInTheDocument();
});

test("Codex participants keep their ChatGPT sign-in and see no budget tile", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({
    ok: true,
    data: [
      {
        ...ACTIVE_ENROLLMENT,
        runtime: { framework_version: "codex", display_name: "Codex (install on your machine)", credentials: "own" },
        budget: null,
      },
    ],
  });

  renderJoin({ user: { email: "p@example.com" } }, "/research/my-studies");

  expect(await screen.findByText("Install Codex")).toBeInTheDocument();
  expect(screen.getByText(/sign in with your ChatGPT account/)).toBeInTheDocument();
  expect(screen.queryByText("Budget remaining")).not.toBeInTheDocument();
});

test("a custom consent form needs its required statements and sends the reviewed version", async () => {
  const consent = {
    custom: true,
    document: "About this study\nContact: https://example.org/contact",
    notice: "The platform records metadata.",
    statements: [
      { id: "participate", text: "I agree to take part.", required: true },
      { id: "future-use", text: "My data may be reused.", required: false },
    ],
    digest: "a".repeat(64),
  };
  api.resolveResearchJoinCode.mockResolvedValue({
    ok: true,
    data: { study: { studyId: "study-1", name: "Consent study" }, consentText: consent.notice, consent },
  });
  api.redeemResearchJoinCode.mockResolvedValue({ ok: true, data: { study_id: "study-1", status: "ACTIVE" } });

  renderJoin();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));

  expect(await screen.findByText(/About this study/)).toBeInTheDocument();
  expect(screen.getByRole("link", { name: "https://example.org/contact" })).toHaveAttribute("rel", "noopener noreferrer");
  expect(screen.getByText("What the platform records")).toBeInTheDocument();
  expect(screen.getByText("The platform records metadata.")).toBeInTheDocument();

  fireEvent.click(screen.getByLabelText(/my data may be reused/i));
  fireEvent.click(screen.getByRole("button", { name: "Accept and join" }));
  expect(await screen.findByText(/tick every required consent statement/i)).toBeInTheDocument();
  expect(api.redeemResearchJoinCode).not.toHaveBeenCalled();

  fireEvent.click(screen.getByLabelText(/i agree to take part/i));
  fireEvent.click(screen.getByRole("button", { name: "Accept and join" }));
  await waitFor(() =>
    expect(api.redeemResearchJoinCode).toHaveBeenCalledWith("JOIN1234", true, {
      digest: "a".repeat(64),
      statements: { participate: true, "future-use": true },
    }),
  );
});

test("a changed consent form is reloaded for review instead of joining", async () => {
  const version = (digest, document) => ({
    ok: true,
    data: {
      study: { studyId: "study-1", name: "Consent study" },
      consentText: "notice",
      consent: { custom: true, document, notice: "notice", statements: [{ id: "ok", text: "I agree.", required: true }], digest },
    },
  });
  api.resolveResearchJoinCode
    .mockResolvedValueOnce(version("b".repeat(64), "First version"))
    .mockResolvedValueOnce(version("c".repeat(64), "Second version"));
  api.redeemResearchJoinCode.mockResolvedValue({ ok: false, status: 409, code: "CONSENT_CHANGED", error: "changed" });

  renderJoin();
  fireEvent.change(screen.getByLabelText("Join code"), { target: { value: "JOIN1234" } });
  fireEvent.click(screen.getByRole("button", { name: "Review study" }));
  fireEvent.click(await screen.findByLabelText("I agree."));
  fireEvent.click(screen.getByRole("button", { name: "Accept and join" }));

  expect(await screen.findByText("Second version")).toBeInTheDocument();
  expect(screen.getByText(/consent form has changed/i)).toBeInTheDocument();
  expect(screen.getByLabelText("I agree.")).not.toBeChecked();
});

test("my studies shows the consent the participant accepted", async () => {
  api.getMyResearchEnrollments.mockResolvedValue({
    ok: true,
    data: [
      {
        enrollment_id: "e-1",
        study_id: "study-1",
        status: "ACTIVE",
        participant_code: "P-1",
        study: { name: "Consent study" },
        sessions: {},
        activity: {},
        consent: {
          digest: "d".repeat(64),
          document: "Accepted document text",
          notice: "Accepted notice",
          statements: [{ id: "ok", text: "I agree.", required: true }],
          answers: { ok: true },
        },
      },
    ],
  });

  renderJoin({ user: { email: "p@example.com" } }, "/research");
  fireEvent.click(await screen.findByText("Consent you accepted"));
  expect(screen.getByText("Accepted document text")).toBeInTheDocument();
  // A record, not a form: no checkbox on My studies.
  expect(screen.queryByRole("checkbox")).toBeNull();
  expect(screen.getByText(/I agree\./).closest("li").querySelector("title").textContent).toBe("Ticked");
});
