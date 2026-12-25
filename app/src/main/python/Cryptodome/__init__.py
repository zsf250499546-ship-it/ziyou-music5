import sys
import importlib
import importlib.abc
import importlib.machinery
import importlib.util


class _CryptodomeAliasFinder(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path, target=None):
        if fullname.startswith("Cryptodome."):
            real_name = "Crypto" + fullname[len("Cryptodome"):]
            real_spec = importlib.util.find_spec(real_name)
            if real_spec is None:
                return None

            class _AliasLoader(importlib.abc.Loader):
                def create_module(self, spec):
                    mod = importlib.import_module(real_name)
                    sys.modules[fullname] = mod
                    return mod

                def exec_module(self, module):
                    pass

            return importlib.machinery.ModuleSpec(
                fullname,
                _AliasLoader(),
                is_package=(real_spec.submodule_search_locations is not None),
            )
        return None


if not any(isinstance(f, _CryptodomeAliasFinder) for f in sys.meta_path):
    sys.meta_path.insert(0, _CryptodomeAliasFinder())

import Crypto as _Crypto

__version__ = getattr(_Crypto, "__version__", "3.21.0")
