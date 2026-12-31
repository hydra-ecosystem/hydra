# Copyright (c) Facebook, Inc. and its affiliates. All Rights Reserved
import builtins
import os

from omegaconf import OmegaConf

from hydra._internal.config_source_path import (
    file_uri_path,
    is_config_path_name,
    resolve_file_path,
)
from hydra.core.object_type import ObjectType
from hydra.plugins.config_source import ConfigLoadError, ConfigResult, ConfigSource


class FileConfigSource(ConfigSource):
    def __init__(self, provider: str, path: str) -> None:
        if path.find("://") == -1:
            path = f"{self.scheme()}://{path}"
        super().__init__(provider=provider, path=path)
        # Open the folder that a source grant names; the grant check does not follow links.
        self._root = os.path.abspath(file_uri_path(self.path))

    @staticmethod
    def scheme() -> str:
        return "file"

    def load_config(self, config_path: str) -> ConfigResult:
        normalized_config_path = self._normalize_file_name(config_path)
        full_path = resolve_file_path(self._root, normalized_config_path)
        if not os.path.exists(full_path):
            raise ConfigLoadError(f"Config not found : {full_path}")

        with open(full_path, encoding="utf-8") as f:
            header_text = f.read(512)
            header = ConfigSource._get_header_dict(header_text)
            f.seek(0)
            cfg = OmegaConf.load(f)
            return ConfigResult(
                config=cfg,
                path=f"{self.scheme()}://{self.path}",
                provider=self.provider,
                header=header,
            )

    def available(self) -> bool:
        return self.is_group("")

    def is_group(self, config_path: str) -> bool:
        full_path = resolve_file_path(self._root, config_path)
        return os.path.isdir(full_path)

    def is_config(self, config_path: str) -> bool:
        config_path = self._normalize_file_name(config_path)
        full_path = resolve_file_path(self._root, config_path)
        return os.path.isfile(full_path)

    def list(
        self, config_path: str, results_filter: ObjectType | None
    ) -> builtins.list[str]:
        files: list[str] = []
        full_path = resolve_file_path(self._root, config_path)
        for file in os.listdir(full_path):
            if file in ("__pycache__", "__init__.py") or not is_config_path_name(file):
                continue
            file_path = os.path.join(config_path, file)
            for object_type, check in (
                (ObjectType.GROUP, self.is_group),
                (ObjectType.CONFIG, self.is_config),
            ):
                if check(file_path) and (
                    results_filter is None or results_filter == object_type
                ):
                    name = (
                        file.rsplit(".", 1)[0]
                        if object_type == ObjectType.CONFIG
                        else file
                    )
                    files.append(name)

        return sorted(list(set(files)))
