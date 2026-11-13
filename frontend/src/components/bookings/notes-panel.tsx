"use client";

import { useState } from "react";

import { Button } from "@/components/ui/button";
import { Checkbox } from "@/components/ui/checkbox";
import { Label } from "@/components/ui/label";
import { Textarea } from "@/components/ui/textarea";
import type { BookingNote } from "@/types/bookings";

interface NotesPanelProps {
  notes: BookingNote[];
  onAddNote: (content: string, isInternal: boolean) => Promise<void>;
  /** Only admins can write (or read) internal notes — the API refuses
   * anyone else — so the option is only offered to them. */
  canMarkInternal?: boolean;
}

export function NotesPanel({ notes, onAddNote, canMarkInternal = false }: NotesPanelProps) {
  const [content, setContent] = useState("");
  const [isInternal, setIsInternal] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const handleSubmit = async () => {
    if (content.trim().length === 0) return;
    setSubmitting(true);
    setError(null);
    try {
      await onAddNote(content.trim(), canMarkInternal && isInternal);
      setContent("");
      setIsInternal(false);
    } catch (err) {
      setError(err instanceof Error ? err.message : "Couldn't add that note.");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <div className="space-y-3">
      {notes.length > 0 && (
        <div className="space-y-3">
          {notes.map((note) => (
            <div key={note.id} className="rounded-md border border-border bg-card p-3 text-sm">
              <p className="text-foreground">{note.content}</p>
              <p className="mt-1 text-xs text-muted-foreground">
                {note.author?.full_name || note.author?.username} ·{" "}
                {new Date(note.created_at).toLocaleDateString()}
                {note.is_internal && " · Internal (admins only)"}
              </p>
            </div>
          ))}
        </div>
      )}
      <div className="space-y-2">
        <Textarea
          value={content}
          onChange={(e) => setContent(e.target.value)}
          placeholder={
            canMarkInternal && isInternal
              ? "Add a note only admins can see…"
              : "Add a note for everyone on this project…"
          }
          rows={2}
        />
        {canMarkInternal && (
          <div className="flex items-center gap-2">
            <Checkbox
              id="note-internal"
              checked={isInternal}
              onChange={(e) => setIsInternal(e.target.checked)}
            />
            <Label htmlFor="note-internal" className="text-sm font-normal text-muted-foreground">
              Internal — visible to admins only
            </Label>
          </div>
        )}
        {error && <p className="text-sm text-destructive">{error}</p>}
        <Button size="sm" variant="outline" onClick={handleSubmit} disabled={submitting || content.trim().length === 0}>
          {submitting ? "Adding…" : "Add Note"}
        </Button>
      </div>
    </div>
  );
}