# Sourced by the two project installers only when the daily profile is in use.
# Keep the original selection in the same atomic manifest as the active links.
select_daily_skills() {
    local inventory="$1" out="$2" previous="" name packages dep
    if [[ -f "$MANIFEST_PATH" ]]; then
        previous="$(awk -F'\t' '$1=="daily_previous"{print $2;exit}' "$MANIFEST_PATH")"
    fi
    [[ -z "$SELECT_GROUPS$SELECT_SKILLS$EXCLUDE_SKILLS" && "$NEW_POLICY" != add ]] ||
        die "restore the previous skill selection with --restore-skills before changing it"
    if $SELECT_ALL; then
        [[ "$DAILY_MODE" == auto ]] || die "--all conflicts with the daily selection"
        awk -F'|' '$1=="skill"{print $2}' "$inventory" > "$out"
        return
    fi
    if [[ "$DAILY_MODE" == restore ]]; then
        [[ -n "$previous" ]] || die "no previous daily selection in $MANIFEST_PATH"
        printf '%s\n' "$previous" | tr ',' '\n' > "$out"
    else
        if [[ -n "${BASE_PACKAGE:-}" ]]; then
            packages="$(selected_packages | paste -sd, -)"
            [[ "$packages" == "$BASE_PACKAGE" ]] || die "daily mode requires the base Codex package"
            if [[ -f "$MANIFEST_PATH" ]]; then
                packages="$(awk -F'\t' '$1=="packages"{print $2;exit}' "$MANIFEST_PATH")"
                [[ -z "$packages" || "$packages" == "$BASE_PACKAGE" ]] ||
                    die "the existing Codex overlay must be kept in its regular installation"
            fi
        fi
        if [[ -z "$previous" ]]; then
            previous="$(awk -F'\t' '$1=="skill"{print $2}' "$MANIFEST_DATA" | paste -sd, -)"
            [[ -n "$previous" ]] ||
                previous="$(awk -F'|' '$1=="skill"{print $2}' "$inventory" | paste -sd, -)"
        fi
        DAILY_PREVIOUS="$previous"
        printf '%s\n' research-lit data-probe eval-contract experiment-bridge \
            run-experiment monitor-experiment research-review render-html > "$out"
        # Nested calls resolve in the complete source tree even without a menu link.
        local pack="$ARIS_REPO/skills"
        [[ -z "${BASE_PACKAGE:-}" ]] || pack="$pack/$BASE_PACKAGE"
        DAILY_GUIDE="Daily mode. For any requested or nested ARIS skill missing from the menu, read and follow only its file at \`$pack/<skill-name>/SKILL.md\`. Resolve assets relative to that directory. Preserve the same evidence, review and budget checks. Read the current project handoff in \`.aris/autoresearch_state.json\` when present. Open history only when needed."
    fi
    while IFS= read -r name; do
        is_safe_name "$name" && upstream_has_skill "$name" "$inventory" ||
            die "skill unavailable for this selection: $name"
        if [[ -n "$DAILY_PREVIOUS" ]] && catalog_ok; then
            for dep in $(catalog_requires "$name"); do
                upstream_has_skill "$dep" "$inventory" || die "missing on-demand skill: $dep"
            done
        fi
    done < "$out"
}
