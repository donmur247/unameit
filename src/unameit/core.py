"""Core library of UNameIt."""

import re
from collections.abc import Callable
from pathlib import Path
from typing import Any

from omegaconf import DictConfig, ListConfig, OmegaConf

from unameit.log import Logger
from unameit.util import (
    OPTIONAL_GROUP_PATTERN,
    OS_KEYS,
    TOKEN_PATTERN,
    current_os,
    find_tokens_from_template,
    get_all_keys,
    resolve_optional_groups,
    strip_boundary_slashes,
    substitute_tokens,
)

logger = Logger(__name__)


class UNameIt:
    """Core class definition of UNameIt."""

    TEMPLATE_KEY = "templates"
    TOKEN_KEY = "tokens"

    def __init__(self, config_dir: str) -> None:
        """Constructor method."""
        self._config_dir: Path = Path(config_dir)
        if not self._config_dir.exists() or not self._config_dir.is_dir():
            raise OSError(
                f"Configuration dir '{self._config_dir.as_posix()}' doesn't exist or not a directory"
            )
        self._config_file: Path = Path()

        # Init to empty config
        self._conf = OmegaConf.create()
        self._tokens: DictConfig = OmegaConf.create()
        self._templates: DictConfig = OmegaConf.create()

        logger.info(
            "UNameIt initialized using config dir '%s'", self._config_dir.as_posix()
        )

    @property
    def config_dir(self) -> str:
        """Property to return configuration dir.

        Returns:
            str: Full path of configuration directory.
        """
        return self._config_dir.as_posix()

    @property
    def config_file(self) -> str:
        """Property to return configuration file.

        Returns:
            str: Full path of configuration file.
        """
        return self._config_file.as_posix()

    @property
    def conf(self) -> DictConfig | ListConfig:
        """Property to return dict or list config.

        Returns:
            DictConfig: DictConfig or ListConfig object.
        """
        return self._conf

    @property
    def tokens(self) -> list[str]:
        """Property to return token keys from the config.

        Returns:
            list[str]: List of tokens.
        """
        return [str(k) for k in self._tokens]

    @property
    def templates(self) -> list[str]:
        """Property to return main template keys from the config.

        Returns:
            list[str]: List of main template keys.
        """
        return [str(k) for k in self._templates]

    @property
    def all_templates(self) -> list[str]:
        """Property to return all template keys from the config.

        Returns:
            list[str]: List of all template keys.
        """
        return get_all_keys(self._templates)

    def _validate(self) -> None:
        """Validate the config after loading."""
        if not self._conf:
            raise ValueError("No config loaded")

        sections = self._conf.keys()
        if self.TEMPLATE_KEY not in sections:
            raise ValueError("No templates section in config")

        if self.TOKEN_KEY not in sections:
            raise ValueError("No tokens section in config")

        self._validate_os_mappings()

    def _validate_os_mappings(self) -> None:
        """Validate each token, and the `os` mapping of tokens that define one.

        Raises:
            ValueError: If a token isn't a mapping, `os` isn't a mapping, an OS key is
                unknown, or an OS value isn't a string.
        """
        for name, token in (self._conf.tokens or {}).items():
            if not isinstance(token, DictConfig):
                raise TypeError(f"Token '{name}' must be a mapping")
            if "os" not in token:
                continue

            os_values = token.get("os")
            if not isinstance(os_values, DictConfig):
                raise TypeError(f"'os' of token '{name}' must be a mapping")
            for os_name, value in os_values.items():
                if os_name not in OS_KEYS:
                    raise ValueError(
                        f"Unknown OS '{os_name}' in token '{name}', "
                        f"expected one of: {', '.join(sorted(OS_KEYS))}"
                    )
                if value is not None and not isinstance(value, str):
                    raise ValueError(
                        f"Value for OS '{os_name}' in token '{name}' must be a string"
                    )

    def _resolve_default(self, token: str) -> str | None:
        """Resolve the default value of a token for the current OS.

        The `os` entry for the current OS wins if it is set (an empty string is a valid,
        explicit value). Otherwise `default` is used.

        Args:
            token (str): Token name to resolve.

        Returns:
            str | None: Resolved value, or None if the token has no value for this OS.
        """
        token_conf = self._tokens.get(token)
        if token_conf is None:
            return None

        os_values = token_conf.get("os")
        if os_values is not None:
            value = os_values.get(current_os())
            if value is not None:
                return str(value)

        value = token_conf.get("default")
        return None if value is None else str(value)

    def _replace_tokens_with_defaults(
        self, template: str, tokens: list[str], payload: dict[str, Any]
    ) -> str:
        """Replace tokens in template with payload values, falling back to defaults.

        Payload values take precedence over the defaults for the current OS. Optional groups are
        resolved first. The template is scanned once, so substituted values are never scanned for
        tokens again.

        Args:
            template (str): Template string to replace tokens in.
            tokens (list[str]): List of tokens to replace in template.
            payload (dict[str, Any]): Dictionary of token values to replace with.

        Returns:
            str: Template string with tokens replaced.
        """
        values: dict[str, str] = {}
        for token in tokens:
            if token in payload:
                values[token] = str(payload[token])
            else:
                default = self._resolve_default(token)
                if default is not None:
                    values[token] = default
        template = resolve_optional_groups(template, values)
        return substitute_tokens(template, values)

    def _build_search_pattern_from_template(
        self, template: str, end: int | None = None
    ) -> str:
        """Build search pattern from template string.

        Literal parts are escaped and matched verbatim. Path roots (tokens defining `os`)
        match their literal value for the current OS, with slashes normalized the same way
        as in build_path(). Other tokens become named groups using the pattern set in the
        config (matched one or more times), falling back to any non-empty path segment
        when the token defines no pattern. Optional groups (brackets containing a token) may be
        absent from the path.

        Args:
            template (str): Template string to build pattern from.
            end (int | None): Position in template to stop at (exclusive). Defaults to the
                whole template.

        Returns:
            str: Search pattern string.
        """
        end = len(template) if end is None else end
        seen: set[str] = set()

        def render(token: str, match: re.Match[str]) -> str:
            if token in seen:
                # Repeated token: use a back reference so it must match the same value.
                return f"(?P={token})"
            seen.add(token)
            return self._token_group(token, template, match)

        return self._span_pattern(template, 0, end, render)

    def _span_pattern(
        self,
        template: str,
        start: int,
        stop: int,
        render: Callable[[str, re.Match[str]], str],
    ) -> str:
        """Build the regex for template[start:stop], with its optional groups.

        Optional groups become optional regex groups. A group that sits between two slashes
        owns the second one, so that slash is part of the optional part, the same way
        resolve_optional_groups() drops or keeps it when building.

        Args:
            template (str): Template string the span belongs to.
            start (int): Start of the span in template.
            stop (int): End of the span in template (exclusive).
            render (Callable[[str, re.Match[str]], str]): Returns the regex for one token
                reference, given the token name and its match in template.

        Returns:
            str: Regex string for the span.
        """
        search_pattern = ""
        pos = start
        for group in OPTIONAL_GROUP_PATTERN.finditer(template, start, stop):
            if not TOKEN_PATTERN.search(group.group(1)):
                continue  # Brackets without tokens are literal text.
            owns_slash = (
                group.start() > 0
                and template[group.start() - 1] == "/"
                and group.end() < stop
                and template[group.end()] == "/"
            )
            search_pattern += self._tokens_pattern(template, pos, group.start(), render)
            inner = self._tokens_pattern(template, group.start(1), group.end(1), render)
            search_pattern += f"(?:{inner}/)?" if owns_slash else f"(?:{inner})?"
            pos = group.end() + 1 if owns_slash else group.end()
        return search_pattern + self._tokens_pattern(template, pos, stop, render)

    def _tokens_pattern(
        self,
        template: str,
        start: int,
        stop: int,
        render: Callable[[str, re.Match[str]], str],
    ) -> str:
        """Build the regex for a span of template that has no optional groups.

        Args:
            template (str): Template string the span belongs to.
            start (int): Start of the span in template.
            stop (int): End of the span in template (exclusive).
            render (Callable[[str, re.Match[str]], str]): Returns the regex for one token
                reference, given the token name and its match in template.

        Returns:
            str: Regex string for the span.
        """
        search_pattern = ""
        pos = start
        for match in TOKEN_PATTERN.finditer(template, start, stop):
            search_pattern += re.escape(template[pos : match.start()])
            search_pattern += render(match.group(1), match)
            pos = match.end()
        return search_pattern + re.escape(template[pos:stop])

    def _token_group(self, token: str, template: str, match: re.Match[str]) -> str:
        """Return the named group regex for one occurrence of a token in a template.

        Args:
            token (str): Token name.
            template (str): Template the occurrence belongs to.
            match (re.Match[str]): Match of the `@{token}` occurrence in template.

        Returns:
            str: Named group regex for the token.
        """
        token_conf = self._tokens.get(token)
        if token_conf is not None and "os" in token_conf:
            root = self._resolve_default(token)
            if root is not None:
                has_lead = match.start() > 0 and template[match.start() - 1] == "/"
                has_trail = template[match.end() : match.end() + 1] == "/"
                literal = strip_boundary_slashes(root, has_lead, has_trail)
                return f"(?P<{token}>{re.escape(literal)})"
        if token_conf is not None and "pattern" in token_conf:
            return f"(?P<{token}>(?:{token_conf.pattern})+)"
        return f"(?P<{token}>[^/]+)"

    def _token_value_regex(
        self, token: str, template: str, match: re.Match[str]
    ) -> str | None:
        """Return the regex for a token's value in a regex template.

        A token with a pattern uses the pattern, repeated one or more times as extract_path()
        does. Otherwise a token with a default uses its default for the current OS, as literal
        text.

        Args:
            token (str): Token name.
            template (str): Template the reference belongs to.
            match (re.Match[str]): Match of the `@{token}` reference in template.

        Returns:
            str | None: Regex for the token's value, or None if the token has neither a pattern
                nor a default.
        """
        token_conf = self._tokens.get(token)
        pattern = token_conf.get("pattern") if token_conf is not None else None
        if pattern is not None:
            return f"(?:{pattern})+"
        default = self._resolve_default(token)
        if default is not None:
            has_lead = match.start() > 0 and template[match.start() - 1] == "/"
            has_trail = template[match.end() : match.end() + 1] == "/"
            return re.escape(strip_boundary_slashes(default, has_lead, has_trail))
        return None

    def _get_template(self, template_name: str) -> str | None:
        """Return the template string for a template name.

        Dots select nested templates, e.g. `assets.root`, and interpolations are resolved.

        Args:
            template_name (str): Template name to look up.

        Returns:
            str | None: The template string, or None if the name is empty, not found, or
                doesn't refer to a string template.
        """
        if not template_name:
            return None
        template = OmegaConf.select(self._templates, template_name)
        return template if isinstance(template, str) else None

    def _match_prefix(
        self, template: str, path: str
    ) -> tuple[dict[str, Any], int, int] | None:
        """Match the longest leading part of a template against the start of the path.

        Args:
            template (str): Template string to match.
            path (str): Path string to match against.

        Returns:
            tuple[dict[str, Any], int, int] | None: A tuple of tokens, cut position, and match end position, or None if no match is found.
        """
        groups = [group.span() for group in OPTIONAL_GROUP_PATTERN.finditer(template)]
        cuts = [
            i
            for i, char in enumerate(template)
            if char == "/"
            and i > 0
            and not any(start < i < end for start, end in groups)
        ]
        cuts.append(len(template))

        for cut in reversed(cuts):
            pattern = self._build_search_pattern_from_template(template, cut)
            matched = re.match(pattern + r"(?=/|\Z)", path)
            if matched is not None:
                tokens = {k: v for k, v in matched.groupdict().items() if v is not None}
                return tokens, cut, matched.end()
        return None

    def get_raw_template(self, template_name: str) -> str | None:
        """Get raw template string from provided template name. This will return unresolved
        template string as-is, without any interpolation or resolution.

        Args:
            template_name (str): Template name to look up.

        Returns:
            str | None: The raw template string, or None if the name is empty or not found.
        """
        if not template_name:
            return None
        template = OmegaConf.select(self._templates, template_name)
        return template if isinstance(template, str) else None

    def get_regex_template(self, template_name: str) -> str | None:
        """Get raw regex template string from provided template name. It will try to resolve
        any token references in the template string with the token's regex pattern if defined.
        A token without a pattern uses its default value for the current OS, as literal text. A
        token with neither is kept as its reference. Each resolved token is a named group, built
        the same way extract_path() builds them. Optional bracket groups become optional.

        Args:
            template_name (str): Template name to look up. Dots select nested templates, e.g.
                `assets.root`.

        Returns:
            str | None: The raw regex template string, or None if the name is empty or not found.
        """
        template = self.get_raw_template(template_name)
        if not template:
            return None

        seen: set[str] = set()

        def render(token: str, match: re.Match[str]) -> str:
            value = self._token_value_regex(token, template, match)
            if value is None:
                return re.escape(f"@{{{token}}}")  # No value, so keep the reference.
            if token in seen:
                return f"(?P={token})"  # Repeated token: it must match the same value.
            seen.add(token)
            return f"(?P<{token}>{value})"

        return self._span_pattern(template, 0, len(template), render)

    def load(self, config_file: str) -> None:
        """Load config from provided config file.

        Args:
            config_file (str): Configuration file.
        """
        self._config_file = self._config_dir / config_file
        self._conf = OmegaConf.load(self.config_file)
        self._validate()
        self._tokens = self._conf.tokens
        self._templates = self._conf.templates

        logger.info("Config loaded from '%s'", self._config_file.as_posix())

    def build_path(self, template_name: str, payload: dict[str, Any]) -> str | None:
        """Build path from selected template and payload data.

        Optional bracket groups, e.g. `[.@{udim}.]`, are left out when a token in them has no
        value.

        Args:
            template_name (str): Template name to use. Dots select nested templates, e.g.
                `assets.root`.
            payload (dict[str, Any]): Data to use for template substitution.

        Returns:
            str | None: Full path of built template, or None if template not found.
        """
        template = self._get_template(template_name)
        if not template:
            return None

        tokens = find_tokens_from_template(template)
        if not tokens:
            return None
        logger.debug("Build tokens: %s", tokens)

        result = self._replace_tokens_with_defaults(template, tokens, payload)
        logger.debug("Build result: %s", result)

        return result

    def extract_path(
        self, template_name: str, path: str, exact: bool = True
    ) -> dict[str, Any]:
        """Extract tokens from an input path and return a dictionary with matching tokens and values.

        Tokens are extracted from the path using the template tokens defined in the config.
        Optional bracket groups, e.g. `[.@{udim}.]`, may be absent from the path, and their tokens
        are then left out of the result.
        Tokens that define `os` are path roots: they match their value for the current OS
        (falling back to `default`). For example, on Linux with the `@{root}/@{project}` template
        and root default `/projects`, `/projects/superdude` returns
        `{"root": "/projects", "project": "superdude"}`.

        Args:
            template_name (str): The name of the template to use for extracting tokens.
                Dots select nested templates, e.g. `assets.root`.
            path (str): The input path to unpack.
            exact (bool, optional): If True, the whole path must match the template. If False,
                the longest leading part of the template that matches the path is extracted.
                Path elements left over, or from the first mismatch onward, are returned as a
                list of strings under `not_matched`. Defaults to True.

        Returns:
            dict[str, Any]: A dictionary mapping tokens to their unpacked values.
                Empty dictionary if the template is not found, or if `exact` is True and the
                path doesn't match the template. When `exact` is False, the dictionary always
                has a `not_matched` key.
        """
        search_pattern: str = ""
        result: dict[str, Any] = {}
        template = self._get_template(template_name)
        if not template:
            return result

        if exact:
            search_pattern = self._build_search_pattern_from_template(template)
            logger.debug("Extract pattern: %s", search_pattern)

            # Match the built pattern against the whole path and collect the named groups.
            matched = re.fullmatch(search_pattern, path)
            if matched:
                # Optional groups that didn't match are None, so they are left out.
                result = {k: v for k, v in matched.groupdict().items() if v is not None}
            return result

        # Try the longest template prefix first. Prefixes end at a template "/" separator outside
        # optional groups (or at the end of the template), and the match must be followed by "/"
        # or the end of the path, so a token never matches part of a path element.
        groups = [group.span() for group in OPTIONAL_GROUP_PATTERN.finditer(template)]
        cuts = [
            i
            for i, char in enumerate(template)
            if char == "/"
            and i > 0
            and not any(start < i < end for start, end in groups)
        ]
        cuts.append(len(template))
        matched: re.Match[str] | None = None
        for cut in reversed(cuts):
            search_pattern = self._build_search_pattern_from_template(template, cut)
            matched = re.match(search_pattern + r"(?=/|\Z)", path)
            if matched:
                break
        logger.debug("Extract pattern: %s", search_pattern)

        remainder = path
        if matched:
            result = {k: v for k, v in matched.groupdict().items() if v is not None}
            remainder = path[matched.end() :]
        result["not_matched"] = [part for part in remainder.split("/") if part]
        return result

    def extract_possible_matches(self, path: str) -> list[dict[str, Any]]:
        """Extract all possible matches from provided path. This method will return a list
        of all possible matches, each with a `matched` key containing the matched path,
        the name of the matching template, and
        a `not_matched` key containing any remaining path that could not be matched.

        Args:
            path (str): The path to extract matches from.

        Returns:
            list[dict[str, Any]]: A list of all possible matches, each with a `matched` key
                and a `not_matched` key.
        """
        candidates: list[tuple[tuple[int, bool], str, dict[str, Any], list[str]]] = []
        template_names = get_all_keys(self._templates)
        for name in template_names:
            template = self.get_raw_template(name)
            if not template:
                continue

            found = self._match_prefix(template, path)
            if found is None:
                continue

            tokens, template_end, path_end = found
            literal: int = path_end - sum(len(value) for value in tokens.values())
            rank: tuple[int, bool] = (literal, template_end == len(template))
            not_matched: list[str] = [
                part for part in path[path_end:].split("/") if part
            ]
            candidates.append((rank, name, tokens, not_matched))

        if not candidates:
            return []

        best = max(rank for rank, _, _, _ in candidates)
        return [
            {**tokens, "not_matched": not_matched, "template_name": name}
            for rank, name, tokens, not_matched in sorted(
                candidates, key=lambda x: x[1]
            )
            if rank == best
        ]
