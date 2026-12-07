import torch
from pathlib import Path
import json

# Load retina model
model_path = Path("models/research/retina-fundus-pilot-v1")
card = json.loads((model_path / "model_card.json").read_text())

print("=" * 60)
print("BEST MODEL: Diabetic Retinopathy Detection")
print("=" * 60)
print(f"Model: {card['model']}")
print(f"Architecture: {card['architecture']}")
print(f"Classes: {', '.join(card['classes'])}")
print(f"Test Accuracy: {card['test_balanced_accuracy']:.1%}")
print(f"Dataset Size: {sum(card['split_counts'].values())} images")
print(f"Best Epoch: {card['best_epoch']}/{card['epochs_completed']}")
print("\nPer-Class F1-Scores:")
for cls, metrics in card['test_report'].items():
    if cls not in ['accuracy', 'macro avg', 'weighted avg']:
        print(f"  {cls:25s}: {metrics['f1-score']:.1%}")
print("=" * 60)
