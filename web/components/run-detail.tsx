"use client";

import Link from "next/link";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";

import { StatusBadge } from "@/components/status-badge";
import { Button, buttonVariants } from "@/components/ui/button";
import { Card, CardContent, CardHeader, CardTitle } from "@/components/ui/card";
import { Skeleton } from "@/components/ui/skeleton";
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from "@/components/ui/table";
import { cancelRun, fetchRun } from "@/lib/api";
import type { RunStatus } from "@/lib/types";
import { decodeJsonBytes, formatTimestamp } from "@/lib/utils";

const TERMINAL: RunStatus[] = ["succeeded", "failed", "cancelled"];

function JsonBlock({ label, value }: { label: string; value: string | undefined }) {
  const text = decodeJsonBytes(value);
  if (!text) return null;
  return (
    <div className="space-y-1">
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <pre className="overflow-auto rounded-md bg-muted p-3 text-xs">{text}</pre>
    </div>
  );
}

export function RunDetail({ id }: { id: string }) {
  const qc = useQueryClient();
  const {
    data: run,
    isLoading,
    isError,
    error,
  } = useQuery({
    queryKey: ["run", id],
    queryFn: () => fetchRun(id),
    refetchInterval: 3000,
  });

  const cancel = useMutation({
    mutationFn: () => cancelRun(id),
    // Refetch on failure too: a 409 or 404 means the run changed under us, and the page should
    // show the state that blocked the cancel rather than keep offering a Cancel button. The
    // invalidations are deliberately not returned: react-query awaits a promise returned from
    // onSettled before it settles the mutation, which would hide the cancel error (and keep the
    // button disabled) until a slow or hung refetch finished.
    onSettled: () => {
      void qc.invalidateQueries({ queryKey: ["run", id] });
      void qc.invalidateQueries({ queryKey: ["runs"] });
    },
  });

  if (isLoading) return <Skeleton className="h-40 w-full" />;
  // A failed refetch keeps the last known run (react-query leaves `data` in place), so the page,
  // and any cancel error on it, stay visible; only a run we never loaded is a load failure.
  if (!run) {
    return isError ? (
      <p className="text-sm text-destructive">Failed to load run: {(error as Error).message}</p>
    ) : null;
  }

  const canCancel = !TERMINAL.includes(run.status);

  return (
    <div className="space-y-4">
      <Card>
        <CardHeader className="flex-row items-center justify-between">
          <CardTitle className="font-mono text-base">{run.id}</CardTitle>
          <div className="flex items-center gap-3">
            <StatusBadge status={run.status} />
            <Link
              href={`/runs/${id}/trace`}
              className={buttonVariants({ variant: "outline", size: "sm" })}
            >
              View trace
            </Link>
            {canCancel && (
              <Button
                variant="destructive"
                size="sm"
                onClick={() => cancel.mutate()}
                disabled={cancel.isPending}
              >
                {cancel.isPending ? "Cancelling…" : "Cancel"}
              </Button>
            )}
          </div>
        </CardHeader>
        <CardContent className="grid grid-cols-2 gap-3 text-sm">
          {cancel.isError && (
            <p role="alert" className="col-span-2 text-sm text-destructive">
              {cancel.error.message}
            </p>
          )}
          {isError && (
            <p className="col-span-2 text-xs text-muted-foreground">
              Couldn&apos;t refresh this run ({(error as Error).message}); showing the last known
              state.
            </p>
          )}
          <Field label="Workflow" value={run.workflow_id} mono />
          <Field label="Trace" value={run.trace_id} mono />
          <Field label="Submitted by" value={run.submitted_by || "—"} />
          <Field label="Submitted at" value={formatTimestamp(run.submitted_at)} />
        </CardContent>
      </Card>

      <Card>
        <CardHeader>
          <CardTitle className="text-sm">Tasks</CardTitle>
        </CardHeader>
        <CardContent>
          <Table>
            <TableHeader>
              <TableRow>
                <TableHead>Node</TableHead>
                <TableHead>Task</TableHead>
                <TableHead>Status</TableHead>
                <TableHead>Attempts</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {run.tasks.length > 0 ? (
                run.tasks.map((task) => (
                  <TableRow key={task.id}>
                    <TableCell>{task.node_id}</TableCell>
                    <TableCell className="font-mono text-xs">{task.id}</TableCell>
                    <TableCell>
                      <StatusBadge status={task.status} />
                    </TableCell>
                    <TableCell>{task.attempts}</TableCell>
                  </TableRow>
                ))
              ) : (
                <TableRow>
                  <TableCell colSpan={4} className="text-center text-muted-foreground">
                    No tasks.
                  </TableCell>
                </TableRow>
              )}
            </TableBody>
          </Table>
        </CardContent>
      </Card>

      {(run.input || run.output || run.error) && (
        <Card>
          <CardContent className="space-y-3 pt-4">
            <JsonBlock label="Input" value={run.input} />
            <JsonBlock label="Output" value={run.output} />
            <JsonBlock label="Error" value={run.error} />
          </CardContent>
        </Card>
      )}
    </div>
  );
}

function Field({ label, value, mono }: { label: string; value: string; mono?: boolean }) {
  return (
    <div>
      <p className="text-xs font-medium text-muted-foreground">{label}</p>
      <p className={mono ? "font-mono text-xs" : ""}>{value}</p>
    </div>
  );
}
