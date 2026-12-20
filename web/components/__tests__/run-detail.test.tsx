import { screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { beforeEach, describe, expect, it, vi } from "vitest";

import { RunDetail } from "@/components/run-detail";
import { cancelRun, fetchRun } from "@/lib/api";
import type { RunDetail as RunDetailType } from "@/lib/types";
import { renderWithClient } from "@/test/render";

vi.mock("@/lib/api", () => ({ fetchRun: vi.fn(), cancelRun: vi.fn() }));

const mockFetchRun = vi.mocked(fetchRun);
const mockCancelRun = vi.mocked(cancelRun);

function runDetail(overrides: Partial<RunDetailType> = {}): RunDetailType {
  return {
    id: "run-1",
    workflow_id: "deep_research",
    status: "running",
    submitted_at: "2026-06-14T12:00:00Z",
    submitted_by: "tomiwa",
    trace_id: "trace-1",
    tasks: [{ id: "task-1", run_id: "run-1", node_id: "root", status: "running", attempts: 1 }],
    ...overrides,
  };
}

beforeEach(() => {
  mockFetchRun.mockReset();
  mockCancelRun.mockReset();
});

describe("RunDetail", () => {
  it("renders run metadata and the task tree", async () => {
    mockFetchRun.mockResolvedValue(runDetail());
    renderWithClient(<RunDetail id="run-1" />);
    expect(await screen.findByText("run-1")).toBeInTheDocument();
    expect(screen.getByText("root")).toBeInTheDocument();
    expect(screen.getByText("task-1")).toBeInTheDocument();
  });

  it("shows a Cancel button for a non-terminal run and calls cancelRun", async () => {
    mockFetchRun.mockResolvedValue(runDetail({ status: "running" }));
    mockCancelRun.mockResolvedValue(undefined);
    renderWithClient(<RunDetail id="run-1" />);

    const button = await screen.findByRole("button", { name: "Cancel" });
    await userEvent.click(button);
    await waitFor(() => expect(mockCancelRun).toHaveBeenCalledWith("run-1"));
  });

  it("hides the Cancel button for a terminal run", async () => {
    mockFetchRun.mockResolvedValue(runDetail({ status: "succeeded" }));
    renderWithClient(<RunDetail id="run-1" />);
    await screen.findByText("run-1");
    expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument();
  });

  it("refetches the run after a cancel and shows the final status", async () => {
    mockFetchRun
      .mockResolvedValueOnce(runDetail({ status: "running" }))
      .mockResolvedValue(runDetail({ status: "cancelled" }));
    mockCancelRun.mockResolvedValue(undefined);
    renderWithClient(<RunDetail id="run-1" />);

    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(mockFetchRun).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument(),
    );
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
  });

  it("explains a 409 and refetches so the run shows the state that blocked the cancel", async () => {
    mockFetchRun
      .mockResolvedValueOnce(runDetail({ status: "running" }))
      .mockResolvedValue(runDetail({ status: "succeeded" }));
    mockCancelRun.mockRejectedValue(
      new Error("This run already finished, so it can't be cancelled."),
    );
    renderWithClient(<RunDetail id="run-1" />);

    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));

    expect(await screen.findByRole("alert")).toHaveTextContent(/already finished/i);
    await waitFor(() => expect(mockFetchRun).toHaveBeenCalledTimes(2));
    await waitFor(() =>
      expect(screen.queryByRole("button", { name: "Cancel" })).not.toBeInTheDocument(),
    );
    expect(screen.getByRole("alert")).toBeInTheDocument();
  });

  it("keeps the Cancel button and shows the error when the cancel fails unexpectedly", async () => {
    mockFetchRun.mockResolvedValue(runDetail({ status: "running" }));
    mockCancelRun.mockRejectedValue(new Error("Cancel failed (500)."));
    renderWithClient(<RunDetail id="run-1" />);

    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Cancel failed (500)");
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });

  it("keeps the cancel error and the last known run visible when the refresh also fails", async () => {
    mockFetchRun
      .mockResolvedValueOnce(runDetail({ status: "running" }))
      .mockRejectedValue(new Error("request failed (502): bad gateway"));
    mockCancelRun.mockRejectedValue(
      new Error("This run already finished, so it can't be cancelled."),
    );
    renderWithClient(<RunDetail id="run-1" />);

    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));
    await waitFor(() => expect(mockFetchRun).toHaveBeenCalledTimes(2));

    expect(await screen.findByRole("alert")).toHaveTextContent(/already finished/i);
    expect(screen.getByText("run-1")).toBeInTheDocument();
    expect(screen.getByText(/couldn't refresh/i)).toHaveTextContent(/502/);
    expect(screen.queryByText(/failed to load run/i)).not.toBeInTheDocument();
  });

  it("still shows a load failure when there is no run to show", async () => {
    mockFetchRun.mockRejectedValue(new Error("request failed (500): boom"));
    renderWithClient(<RunDetail id="run-1" />);
    expect(await screen.findByText(/failed to load run/i)).toBeInTheDocument();
  });

  it("shows a cancel failure at once, while the follow-up refetch is still pending", async () => {
    mockFetchRun
      .mockResolvedValueOnce(runDetail({ status: "running" }))
      .mockReturnValue(new Promise(() => {})); // the refetch never settles
    mockCancelRun.mockRejectedValue(new Error("Cancel failed (500)."));
    renderWithClient(<RunDetail id="run-1" />);

    await userEvent.click(await screen.findByRole("button", { name: "Cancel" }));

    expect(await screen.findByRole("alert")).toHaveTextContent("Cancel failed (500)");
    expect(mockFetchRun).toHaveBeenCalledTimes(2);
    expect(screen.getByRole("button", { name: "Cancel" })).toBeEnabled();
  });
});
