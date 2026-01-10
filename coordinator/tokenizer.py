"""
Tokenizer Wrapper - Handles tokenization for Qwen models.
"""

import json
import logging
from pathlib import Path
from typing import List, Optional

logger = logging.getLogger(__name__)

# Try to import HuggingFace tokenizers
try:
    from transformers import AutoTokenizer
    HAS_TRANSFORMERS = True
except ImportError:
    HAS_TRANSFORMERS = False
    logger.warning("transformers not installed - using fallback tokenizer")

try:
    from tokenizers import Tokenizer
    HAS_TOKENIZERS = True
except ImportError:
    HAS_TOKENIZERS = False


class TokenizerWrapper:
    """
    Wrapper for tokenization that works with or without HuggingFace.
    """

    def __init__(self, model_path: str):
        self.model_path = Path(model_path)
        self._tokenizer = None
        self._vocab_size = 0
        self._special_tokens = {}

        self._load_tokenizer()

    def _load_tokenizer(self) -> None:
        """Load tokenizer from model path."""
        # Try HuggingFace transformers first
        if HAS_TRANSFORMERS:
            try:
                self._tokenizer = AutoTokenizer.from_pretrained(
                    str(self.model_path),
                    trust_remote_code=True,
                )
                self._vocab_size = self._tokenizer.vocab_size
                self._special_tokens = {
                    "pad_token_id": self._tokenizer.pad_token_id,
                    "eos_token_id": self._tokenizer.eos_token_id,
                    "bos_token_id": self._tokenizer.bos_token_id,
                }
                logger.info("Loaded tokenizer via transformers")
                return
            except Exception as e:
                logger.warning(f"Failed to load via transformers: {e}")

        # Try tokenizers library
        if HAS_TOKENIZERS:
            tokenizer_path = self.model_path / "tokenizer.json"
            if tokenizer_path.exists():
                try:
                    self._tokenizer = Tokenizer.from_file(str(tokenizer_path))
                    self._vocab_size = self._tokenizer.get_vocab_size()
                    logger.info("Loaded tokenizer via tokenizers library")

                    # Load special tokens from config
                    self._load_special_tokens()
                    return
                except Exception as e:
                    logger.warning(f"Failed to load via tokenizers: {e}")

        # Fallback - load vocab directly
        self._load_fallback_tokenizer()

    def _load_special_tokens(self) -> None:
        """Load special tokens from tokenizer config."""
        config_path = self.model_path / "tokenizer_config.json"
        if config_path.exists():
            with open(config_path) as f:
                config = json.load(f)

            self._special_tokens = {
                "pad_token_id": config.get("pad_token_id"),
                "eos_token_id": config.get("eos_token_id"),
                "bos_token_id": config.get("bos_token_id"),
            }

    def _load_fallback_tokenizer(self) -> None:
        """Load a basic fallback tokenizer."""
        # Try to load vocab from various sources
        vocab_path = self.model_path / "vocab.json"
        if vocab_path.exists():
            with open(vocab_path) as f:
                vocab = json.load(f)
            self._vocab = vocab
            self._vocab_size = len(vocab)
            self._inv_vocab = {v: k for k, v in vocab.items()}
            logger.info("Loaded fallback tokenizer from vocab.json")
        else:
            # Qwen default vocab size
            self._vocab_size = 152064
            self._vocab = None
            logger.warning("No tokenizer found - using placeholder")

        # Load special tokens
        self._load_special_tokens()
        if not self._special_tokens.get("eos_token_id"):
            self._special_tokens["eos_token_id"] = 151643  # Qwen default

    @property
    def vocab_size(self) -> int:
        """Get vocabulary size."""
        return self._vocab_size

    @property
    def eos_token_id(self) -> Optional[int]:
        """Get EOS token ID."""
        return self._special_tokens.get("eos_token_id")

    @property
    def pad_token_id(self) -> Optional[int]:
        """Get pad token ID."""
        return self._special_tokens.get("pad_token_id")

    def encode(
        self,
        text: str,
        add_special_tokens: bool = True,
        max_length: Optional[int] = None,
    ) -> List[int]:
        """
        Encode text to token IDs.

        Args:
            text: Input text
            add_special_tokens: Whether to add special tokens
            max_length: Maximum sequence length (truncate if longer)

        Returns:
            List of token IDs
        """
        if self._tokenizer is None:
            raise RuntimeError("Tokenizer not loaded")

        if HAS_TRANSFORMERS and hasattr(self._tokenizer, "encode"):
            ids = self._tokenizer.encode(
                text,
                add_special_tokens=add_special_tokens,
            )
        elif HAS_TOKENIZERS and hasattr(self._tokenizer, "encode"):
            encoding = self._tokenizer.encode(text)
            ids = encoding.ids
        else:
            # Fallback - very basic character-level tokenization
            ids = [self._vocab.get(c, 0) for c in text]

        if max_length and len(ids) > max_length:
            ids = ids[:max_length]

        return ids

    def decode(
        self,
        token_ids: List[int],
        skip_special_tokens: bool = True,
    ) -> str:
        """
        Decode token IDs to text.

        Args:
            token_ids: Token IDs to decode
            skip_special_tokens: Whether to skip special tokens

        Returns:
            Decoded text
        """
        if self._tokenizer is None:
            raise RuntimeError("Tokenizer not loaded")

        if HAS_TRANSFORMERS and hasattr(self._tokenizer, "decode"):
            return self._tokenizer.decode(
                token_ids,
                skip_special_tokens=skip_special_tokens,
            )
        elif HAS_TOKENIZERS and hasattr(self._tokenizer, "decode"):
            return self._tokenizer.decode(token_ids)
        else:
            # Fallback
            if self._inv_vocab:
                return "".join(self._inv_vocab.get(i, "?") for i in token_ids)
            return f"[{len(token_ids)} tokens]"

    def apply_chat_template(
        self,
        messages: List[dict],
        add_generation_prompt: bool = True,
    ) -> str:
        """
        Apply chat template to messages.

        Args:
            messages: List of {"role": str, "content": str} dicts
            add_generation_prompt: Whether to add prompt for assistant

        Returns:
            Formatted prompt string
        """
        if HAS_TRANSFORMERS and hasattr(self._tokenizer, "apply_chat_template"):
            return self._tokenizer.apply_chat_template(
                messages,
                add_generation_prompt=add_generation_prompt,
                tokenize=False,
            )

        # Fallback Qwen chat template
        prompt = ""
        for msg in messages:
            role = msg["role"]
            content = msg["content"]

            if role == "system":
                prompt += f"<|im_start|>system\n{content}<|im_end|>\n"
            elif role == "user":
                prompt += f"<|im_start|>user\n{content}<|im_end|>\n"
            elif role == "assistant":
                prompt += f"<|im_start|>assistant\n{content}<|im_end|>\n"

        if add_generation_prompt:
            prompt += "<|im_start|>assistant\n"

        return prompt
