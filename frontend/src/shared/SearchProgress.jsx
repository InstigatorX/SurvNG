import React from "react";
import { LoaderCircle } from "lucide-react";

export function SearchProgress({ children = "Searching…" }) {
  return (
    <span className="search-progress" role="status">
      <LoaderCircle size={17} strokeWidth={2.5} className="spin" aria-hidden="true" />
      {children}
    </span>
  );
}
